"""lane cleanupの契約を検証する。"""

from __future__ import annotations

import datetime
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import time
from typing import Any

import pytest
import yaml

from agent_toolkit import atk
from agent_toolkit._atk import (
    agents_exit_session,
    git_sync_lock,
    lane,
    lane_activity,
    lane_records,
    lane_worktree_cleanup,
    managed_temp,
    trial_worktree,
)
from agent_toolkit._atk.managed_temp import auto_sweep
from agent_toolkit._atk.serve import wi_operations
from agent_toolkit._atk.wi import mutations as awi_mutations
from agent_toolkit._atk.wi.mutations import transitions as wi_transitions
from agent_toolkit._common.delegated_session import OWNER_SESSION_ENV
from agent_toolkit._git import command as git_command
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.lane_integration_support import _finalize_lane_for_cleanup, _legacy
from agent_toolkit._testing.lane_support import _create, _invoke, allow_lanes, partially_integrated

pytestmark = pytest.mark.usefixtures("own_process_tree")


def _published_main(repo: pathlib.Path) -> None:
    git_repository.run_git(repo, "remote", "add", "origin", str(repo.parent / "remote.git"))
    git_repository.run_git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git_repository.run_git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")


@pytest.fixture(name="idle_lane")
def _idle_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lane_activity, "process_activity", lambda _worktree: None)


@pytest.mark.parametrize("branch", (False, True))
def test_lane_orphan_cleanup_keeps_registered_trials(tmp_path, monkeypatch, capsys, branch):
    # 自動掃引と明示回収は同じ掃引ロックを使う。  # pyfltr: allow-comment
    monkeypatch.setattr(auto_sweep, "schedule", lambda _now: None)
    # 試行の走査は共用ホストの無関係なプロセスを見ない。実OS走査はtrial_worktree_testが検証する。  # pyfltr: allow-comment
    monkeypatch.setattr(lane_activity, "_external_process_paths", lambda **_kwargs: iter(()))
    repo, _selected, _registered = _create(tmp_path, monkeypatch, capsys)
    _published_main(repo)
    path = managed_temp.create_managed_temp("protected-trial") / "worktree"
    trial = trial_worktree.create(repo, path, branch=branch, hold=True)
    code, listed, stderr = _invoke(capsys, "delete", "--list", "--repo", str(repo))
    assert code == 0, stderr
    assert str(path) not in {entry["worktree"] for entry in listed["orphan_candidates"]}
    code, _deleted, stderr = _invoke(capsys, "delete", "--repo", str(repo))
    assert code == 0 and path.exists(), stderr
    assert trial_worktree.finish(trial.id, expected_path=path, consumed=True, discard=True).removed


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.cpu_limit(4.0, reason="実Gitの候補の一覧から終了時の回収と保持までを確かめる。")
def test_exit_removes_only_disposable_orphan_worktrees(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _selected, _registered = _create(tmp_path, monkeypatch, capsys)
    _published_main(repo)
    (repo / "integrated-only.txt").write_text("記録された統合先だけへの取込み", encoding="utf-8")
    git_repository.commit_all(repo, "対象系統へ取込み")
    monkeypatch.chdir(repo)
    monkeypatch.delenv(OWNER_SESSION_ENV, raising=False)
    deletable = repo.parent / "integrated"
    retained = repo.parent / "with-local-work"
    locked = repo.parent / "locked"
    git_repository.run_git(repo, "worktree", "add", "-b", "orch/integrated", str(deletable))
    git_repository.run_git(repo, "worktree", "add", "-b", "orch/dirty", str(retained))
    git_repository.run_git(repo, "worktree", "add", "--lock", "-b", "orch/locked", str(locked))
    (retained / "notes.txt").write_text("保存する未追跡ファイル", encoding="utf-8")
    monkeypatch.setattr(agents_exit_session, "request_termination", lambda **_kwargs: ("unsupported", None))

    code, listed, stderr = _invoke(capsys, "delete", "--list", "--repo", str(repo))
    assert code == 0, stderr
    paths = {item["worktree"]: item for item in listed["orphan_candidates"]}
    assert paths[str(deletable.resolve())]["removable"]
    assert paths[str(deletable.resolve())]["age_seconds"] >= 0
    assert not paths[str(retained.resolve())]["removable"]
    assert "未追跡" in paths[str(retained.resolve())]["reason"]
    assert paths[str(retained.resolve())]["age_seconds"] >= 0
    assert deletable.is_dir() and retained.is_dir()

    with pytest.raises(SystemExit) as ended:
        atk.main(["agents-exit-session"])
    assert ended.value.code == 0
    result = json.loads(capsys.readouterr().out)["lane_cleanup"]
    assert not deletable.exists()
    assert (retained / "notes.txt").is_file()
    after = json.loads(pathlib.Path(result["result_path"]).read_text(encoding="utf-8"))
    kept = {item["worktree"]: item["reason"] for item in after["orphans"]["retained"]}
    assert "未追跡" in kept[str(retained.resolve())]
    assert "ロック" in kept[str(locked.resolve())] and locked.is_dir()


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.cpu_limit(5.0, reason="実Gitの分類を同じworktree集合で2回行い、通知間の状態変更を確かめる。")
def test_orphan_list_rechecks_each_worktree_without_repeating_status(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _selected, _registered = _create(tmp_path, monkeypatch, capsys)
    _published_main(repo)
    (repo / ".gitignore").write_text("*.local\n", encoding="utf-8")
    (repo / "tracked.txt").write_text("初期状態\n", encoding="utf-8")
    git_repository.commit_all(repo, "検査対象の基点")
    worktrees = {name: repo.parent / name for name in ("clean", "edited", "ignored", "configured", "unmerged")}
    for name, path in worktrees.items():
        git_repository.run_git(repo, "worktree", "add", "-b", f"orch/{name}", str(path))
    git_repository.run_git(repo, "config", "extensions.worktreeConfig", "true")
    git_repository.run_git(
        worktrees["configured"], "config", "--worktree", "branch.orch/configured.description", "ローカル設定"
    )
    git = lane_records.git
    status_paths: list[pathlib.Path] = []

    def count_status(path: pathlib.Path, *arguments: str) -> str:
        if "status" in arguments:
            status_paths.append(path)
        return git(path, *arguments)

    monkeypatch.setattr(lane_records, "git", count_status)

    def list_options() -> dict[str, dict[str, Any]]:
        status_paths.clear()
        code, listed, stderr = _invoke(capsys, "delete", "--list", "--repo", str(repo))
        assert code == 0, stderr
        assert sorted(status_paths) == sorted(path.resolve() for path in worktrees.values())
        return {item["branch"].removeprefix("orch/"): item for item in listed["orphan_candidates"] if item["branch"]}

    first = list_options()
    assert all(first[name]["removable"] for name in ("clean", "edited", "ignored", "unmerged"))
    assert not first["configured"]["removable"] and "branch固有" in first["configured"]["reason"]

    (worktrees["edited"] / "tracked.txt").write_text("未commit\n", encoding="utf-8")
    (worktrees["edited"] / "work.txt").write_text("未追跡\n", encoding="utf-8")
    (worktrees["edited"] / "another.local").write_text("無視対象\n", encoding="utf-8")
    note = worktrees["ignored"] / "notes.local"
    note.write_text("Gitの無視対象\n", encoding="utf-8")
    (worktrees["unmerged"] / "tracked.txt").write_text("未統合\n", encoding="utf-8")
    git_repository.commit_all(worktrees["unmerged"], "未統合の変更")

    second = list_options()
    assert second["clean"]["removable"]
    assert not second["edited"]["removable"]
    assert all(name in second["edited"]["reason"] for name in ("tracked.txt", "work.txt", "another.local"))
    assert not second["ignored"]["removable"] and "notes.local" in second["ignored"]["reason"]
    assert not second["unmerged"]["removable"] and "完全な内容一致" in second["unmerged"]["reason"]
    assert not second["configured"]["removable"] and note.is_file()


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.cpu_limit(4.0, reason="実Gitのworktreeロックを公開CLIの一覧から確認する。")
def test_list_orphans_retains_locked_worktree(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _selected, _registered = _create(tmp_path, monkeypatch, capsys)
    retained = repo.parent / "locked"
    git_repository.run_git(repo, "worktree", "add", "--lock", "-b", "orch/locked", str(retained))

    code, listed, stderr = _invoke(capsys, "delete", "--list", "--repo", str(repo))

    assert code == 0, stderr
    [item] = [item for item in listed["orphan_candidates"] if item["worktree"] == str(retained.resolve())]
    assert not item["removable"]
    assert "ロック" in item["reason"]


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.cpu_limit(4.0, reason="実Gitと公開CLIで未取込みの差分を終了時に保持するか確かめる。")
@pytest.mark.parametrize(
    "case", ["registered", "detached-caller", "explicit", "explicit-wins", "caller-target", "unregistered"]
)
def test_exit_uses_only_the_explicit_or_recorded_integration_target(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    """終了時の登録外回収の判定先を確かめる。

    明示の統合先か、呼出元が登録のある統合先branchを持つ時だけ、その統合先で判定する。  pyfltr: allow-comment
    """
    repo, selected, _registered = _create(tmp_path, monkeypatch, capsys)
    _published_main(repo)
    feature = repo.parent / "feature"
    retained = repo.parent / "not-integrated"
    git_repository.run_git(repo, "worktree", "add", "-b", "feature", str(feature))
    (feature / "feature.txt").write_text("未取込み", encoding="utf-8")
    git_repository.commit_all(feature, "作業中の差分")
    git_repository.run_git(repo, "worktree", "add", "-b", "orch/unmerged", str(retained), "feature")
    git_repository.run_git(repo, "update-ref", "refs/remotes/origin/main", "refs/heads/feature")
    caller = repo if case == "registered" else feature
    if case == "detached-caller":
        git_repository.run_git(feature, "checkout", "--detach")
    elif case in {"caller-target", "explicit-wins"}:
        # 試験の上流は解析できないパスのため、上限の算出を与える。  # pyfltr: allow-comment
        allow_lanes(monkeypatch, 2)
        code, _record, stderr = _invoke(
            capsys,
            "create",
            "--repo",
            str(repo),
            "--base-branch",
            "feature",
            "--lane",
            "lane-02",
            "--selection-file",
            str(selected),
        )
        assert code == 0, stderr
    monkeypatch.chdir(caller)
    monkeypatch.delenv(OWNER_SESSION_ENV, raising=False)
    monkeypatch.setattr(agents_exit_session, "request_termination", lambda **_kwargs: ("unsupported", None))

    args = ["--repo", str(repo)] if case in {"explicit", "explicit-wins"} else []
    with pytest.raises(SystemExit) as ended:
        atk.main(["agents-exit-session", *args])

    assert ended.value.code == 0
    cleanup = json.loads(capsys.readouterr().out)["lane_cleanup"]
    if case == "caller-target":
        # 呼出元のbranchが登録のある統合先なら、そこへ取り込まれた登録外資源を回収する。  # pyfltr: allow-comment
        assert not retained.exists()
        assert "orch/unmerged" not in git_repository.git_output(repo, "branch", "--format=%(refname:short)").split()
        return
    assert (retained / "feature.txt").read_text(encoding="utf-8") == "未取込み"
    assert git_repository.git_output(repo, "rev-parse", "orch/unmerged") == git_repository.git_output(
        repo, "rev-parse", "feature"
    )
    if case in {"registered", "explicit", "explicit-wins"}:
        assert "統合先へ含まれない" in cleanup["orphans"]["retained"][0]["reason"]
    else:
        assert "orphans" not in cleanup
        assert "orphan_cleanup_error" not in cleanup


@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "実Gitの履歴・所有作業先・公開CLIでしか判定できない状態を最小構成" + "で確認する。同群Linux CI所有CPU最大0.426秒。"
    ),
)
def test_recover_retains_resources_and_explains_retry_after_ignore_check_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """中断の中身の判定でignore判定が失敗した時は、原診断と再開条件を返して成果を保持する。  pyfltr: allow-comment"""
    _repo, _selected, record = _create(tmp_path, monkeypatch, capsys)
    partially_integrated(record)
    worktree = pathlib.Path(record["worktree"])
    (worktree / "output").mkdir()
    original = lane.git_command.run

    def fail_ignore(arguments: Any, *args: Any, **kwargs: Any) -> Any:
        if arguments[0] == "check-ignore":
            return subprocess.CompletedProcess(arguments, 128, stdout="", stderr="fatal: invalid configuration")
        return original(arguments, *args, **kwargs)

    monkeypatch.setattr(lane.git_command, "run", fail_ignore)
    code, held, _stderr = _invoke(capsys, "recover", "--lane", "lane-01")
    assert code == 1 and not held["recovered"]
    reason = held["retained"][0]["reason"]
    assert "git check-ignoreが終了128: fatal: invalid configuration" in reason
    assert str(worktree) in reason and "Git設定と読取権限を確認" in reason and "同じlane操作を再実行" in reason
    assert worktree.is_dir() and pathlib.Path(record["record_path"]).is_file()


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.usefixtures("idle_lane")
@pytest.mark.cpu_limit(4.0, reason="実Gitで2本のレーンを作り、公開CLIで1本だけの回収を確かめる。")
def test_delete_with_lane_touches_only_that_lane(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    allow_lanes(monkeypatch, 2)
    repo, selected, first = _create(tmp_path, monkeypatch, capsys)
    code, second, stderr = _invoke(
        capsys,
        "create", "--repo", str(repo), "--base-branch", "main", "--lane", "lane-02", "--selection-file", str(selected),
    )  # fmt: skip
    assert code == 0, stderr

    code, deleted, stderr = _invoke(capsys, "delete", "--lane", "lane-01")

    assert code == 0, stderr
    assert deleted["removed"] == ["lane-01"]
    assert not pathlib.Path(first["record_path"]).exists()
    assert pathlib.Path(second["record_path"]).exists()
    assert pathlib.Path(second["worktree"]).exists()
    code, _out, stderr = _invoke(capsys, "delete", "--lane", "lane-01")
    assert code == 2
    assert "lane-01" in stderr


@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "実Gitの履歴・所有作業先・公開CLIでしか判定できない状態を最小構成" + "で確認する。同群Linux CI所有CPU最大0.426秒。"
    ),
)
def test_delete_recovers_finalized_lane_after_base_history_is_rewritten(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record, worktree, new_head = _finalize_lane_for_cleanup(
        tmp_path, monkeypatch, capsys, feature_name="feature.txt", feature_text="統合済みの成果"
    )
    git_repository.run_git(repo, "commit", "--amend", "-m", "書換え後の統合済み成果")
    assert git_repository.git_output(repo, "rev-parse", "HEAD") != new_head

    code, deleted, stderr = _invoke(capsys, "delete")

    assert code == 0, stderr
    assert deleted["removed"] == ["lane-01"]
    assert record["branch"] not in git_repository.git_output(repo, "branch", "--format=%(refname:short)").splitlines()
    assert not worktree.exists()
    assert not pathlib.Path(record["record_path"]).exists()
    assert str(worktree) not in git_repository.git_output(repo, "worktree", "list", "--porcelain")


@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "実Gitの履歴・所有作業先・公開CLIでしか判定できない状態を最小構成" + "で確認する。同群Linux CI所有CPU最大0.426秒。"
    ),
)
def test_delete_keeps_finalized_lane_with_a_later_commit(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, record, worktree, _head = _finalize_lane_for_cleanup(
        tmp_path, monkeypatch, capsys, feature_name="integrated.txt", feature_text="統合済み"
    )
    (worktree / "later.txt").write_text("未統合", encoding="utf-8")
    git_repository.commit_all(worktree, "統合後の追加成果")

    code, held, stderr = _invoke(capsys, "delete")

    assert code == 1, stderr
    assert held["retained"]
    assert "統合先へ含まれない" in held["retained"][0]["reason"]
    assert "同じlane deleteを再実行" in held["retained"][0]["next_action"]
    assert pathlib.Path(record["record_path"]).exists()
    assert pathlib.Path(record["worktree"]).exists()


@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "実Gitの履歴・所有作業先・公開CLIでしか判定できない状態を最小構成" + "で確認する。同群Linux CI所有CPU最大0.426秒。"
    ),
)
def test_delete_recovers_missing_worktree_registration_without_delete_procedure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = tmp_path / "delete-ran"
    commands = tmp_path / "commands.json"
    commands.write_text(
        json.dumps(
            {"delete": [sys.executable, "-c", "import pathlib,sys;pathlib.Path(sys.argv[1]).touch();sys.exit(17)", str(marker)]}
        ),
        encoding="utf-8",
    )
    _repo, _selected, record = _create(tmp_path, monkeypatch, capsys, "--commands-file", str(commands))
    worktree = pathlib.Path(record["worktree"])
    shutil.rmtree(worktree)

    code, deleted, stderr = _invoke(capsys, "delete")

    assert "を実行できない" not in stderr
    assert code == 0, stderr
    assert deleted["removed"] == ["lane-01"]
    assert deleted["missing"] == [
        {
            "lane": "lane-01",
            "worktree": str(worktree),
            "branch": record["branch"],
            "last_head": record["initial_head"],
            "skipped_procedure": "delete",
        }
    ]
    assert not marker.exists()
    assert "実体の無いレーン登録を回収した" in stderr


@pytest.mark.parametrize("state", ["unregistered", "unready", "legacy", "recovered"])
@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "実Gitの履歴・所有作業先・公開CLIでしか判定できない状態を最小構成" + "で確認する。同群Linux CI所有CPU最大0.426秒。"
    ),
)
def test_delete_recovers_absent_resources_for_each_registration_state(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    repo, _selected, record = _create(tmp_path, monkeypatch, capsys)
    path = pathlib.Path(record["record_path"])
    if state in {"legacy", "recovered"}:
        _legacy(record)
    if state == "recovered":
        partially_integrated(record)
        code, recovered, stderr = _invoke(capsys, "recover", "--lane", "lane-01")
        assert code == 0 and recovered["recovered"], stderr
    else:
        git_repository.run_git(repo, "worktree", "remove", "--force", record["worktree"])
    git_repository.run_git(repo, "branch", "-D", record["branch"])
    if state == "unready":
        stored = json.loads(path.read_text(encoding="utf-8"))
        stored["ready"] = False
        path.write_text(json.dumps(stored, ensure_ascii=False) + "\n", encoding="utf-8")

    code, deleted, stderr = _invoke(capsys, "delete")

    assert "を実行できない" not in stderr
    assert code == 0, stderr
    assert deleted["removed"] == ["lane-01"]
    assert not path.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIXのディレクトリ権限を実機で検証する")
@pytest.mark.parametrize("dirty", [False, True])
@pytest.mark.parametrize("operation", ["delete", "recover"])
@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "実Gitの履歴・所有作業先・公開CLIでしか判定できない状態を最小構成" + "で確認する。同群Linux CI所有CPU最大0.426秒。"
    ),
)
def test_delete_recovers_permissions_before_checking_untracked_work(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], dirty: bool, operation: str
) -> None:
    repo, _selected, record = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    locked = worktree / "locked"
    locked.mkdir()
    payload = locked / "payload"
    payload.write_text("成果", encoding="utf-8")
    if not dirty:
        git_repository.commit_all(worktree, "保存した成果")
        git_repository.run_git(repo, "merge", "--ff-only", record["branch"])
    if operation == "recover":
        partially_integrated(record)
    locked.chmod(0)
    try:
        code, _listed, stderr = _invoke(capsys, "delete", "--list")
        assert code == 0, stderr
        assert stat.S_IMODE(locked.stat().st_mode) == 0
        code, result, stderr = _invoke(capsys, operation, "--session-id", "lane-test-session", "--lane", "lane-01")
        if dirty and operation == "recover":
            assert code == 1, stderr
            assert "未commitまたは未追跡" in result["retained"][0]["reason"]
            assert payload.read_text(encoding="utf-8") == "成果"
            assert pathlib.Path(record["record_path"]).exists()
            assert str(worktree) in git_repository.git_output(repo, "worktree", "list", "--porcelain")
        else:
            assert code == 0, stderr
            if operation == "delete":
                assert result["removed"] == ["lane-01"]
                assert not pathlib.Path(record["record_path"]).exists()
            else:
                assert result["recovered"][0]["phase"] == "done"
            assert not worktree.exists()
            assert str(worktree) not in git_repository.git_output(repo, "worktree", "list", "--porcelain")
    finally:
        if locked.exists():
            locked.chmod(0o700)


@pytest.mark.parametrize("registration", ["retained", "pruned"])
@pytest.mark.parametrize("branch", ["absent", "reachable", "unmerged"])
@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "実Gitの履歴・所有作業先・公開CLIでしか判定できない状態を最小構成" + "で確認する。同群Linux CI所有CPU最大0.426秒。"
    ),
)
def test_missing_worktree_cleanup_distinguishes_branch_state(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    registration: str,
    branch: str,
) -> None:
    repo, _selected, record = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    record_path = pathlib.Path(record["record_path"])
    if branch == "unmerged":
        # 内容の完全一致も統合済みと認めるため、統合先と内容が異なるcommitを作る。  # pyfltr: allow-comment
        (worktree / "unmerged.txt").write_text("保持する未統合成果", encoding="utf-8")
        git_repository.commit_all(worktree, "保持する未統合成果")
    branch_head = git_repository.git_output(repo, "rev-parse", record["branch"])
    original_record = record_path.read_bytes()
    shutil.rmtree(worktree)
    if registration == "pruned":
        git_repository.git_output(repo, "worktree", "prune", "--expire", "now")
    if branch == "absent":
        git_repository.git_output(repo, "update-ref", "-d", "refs/heads/" + record["branch"])

    code, result, stderr = _invoke(capsys, "delete")

    assert "を実行できない" not in stderr
    assert "を実行できない" not in json.dumps(result, ensure_ascii=False)
    assert not worktree.exists()
    if branch == "unmerged":
        assert code == 1
        assert not result["removed"]
        assert len(result["retained"]) == 1
        assert "統合先へ含まれない" in result["retained"][0]["reason"]
        assert "再実行" in result["retained"][0]["next_action"]
        assert "終了1" not in result["retained"][0]["reason"]
        assert record_path.read_bytes() == original_record
        assert git_repository.git_output(repo, "rev-parse", record["branch"]) == branch_head
    else:
        assert code == 0, stderr
        assert result["removed"] == ["lane-01"]
        assert not result["retained"]
        assert not record_path.exists()
        assert result["missing"][0]["last_head"] == record["initial_head"]
        assert "lane=lane-01" in stderr
        assert record["initial_head"] in stderr
        assert str(worktree) not in git_repository.git_output(repo, "worktree", "list", "--porcelain")
        assert record["branch"] not in git_repository.git_output(repo, "branch", "--format=%(refname:short)").splitlines()


@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "実Gitの履歴・所有作業先・公開CLIでしか判定できない状態を最小構成" + "で確認する。同群Linux CI所有CPU最大0.426秒。"
    ),
)
def test_missing_worktree_query_error_keeps_owned_resources(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Git照会の失敗は未統合の説明へ混ぜず、所有登録と残ったbranchを保持する。"""
    repo, _selected, record = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    record_path = pathlib.Path(record["record_path"])
    original_record = record_path.read_bytes()
    branch_head = git_repository.git_output(repo, "rev-parse", record["branch"])
    shutil.rmtree(worktree)
    original_run = lane.git_command.run

    def query_error(arguments: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if arguments[:2] == ["merge-base", "--is-ancestor"]:
            return subprocess.CompletedProcess(arguments, 128, "", "照会に失敗する対照")
        return original_run(arguments, *args, **kwargs)

    monkeypatch.setattr(lane.git_command, "run", query_error)

    code, result, stderr = _invoke(capsys, "delete")

    assert code == 1
    assert not result["removed"]
    reason = result["retained"][0]["reason"]
    assert "終了128" in reason
    assert "照会に失敗する対照" in reason
    assert "統合先へ含まれない" not in reason
    assert "を実行できない" not in reason
    assert "を実行できない" not in stderr
    assert record_path.read_bytes() == original_record
    assert git_repository.git_output(repo, "rev-parse", record["branch"]) == branch_head


@pytest.mark.cpu_limit(2.0, reason="消失した統合先の代替照会でも主作業ツリーが保護されることを実Gitで判定する。")
def test_missing_integration_worktree_does_not_authorize_removing_main(tmp_path, monkeypatch, capsys, idle_lane):
    repo, _selected, record = _create(tmp_path, monkeypatch, capsys)
    target = tmp_path / "integration"
    git_repository.run_git(repo, "worktree", "add", "--detach", str(target))
    git_repository.run_git(repo, "worktree", "remove", str(target))
    path = pathlib.Path(record["record_path"])
    lane_records.save(path, {**record, "repo": str(target), "worktree": str(repo), "branch": "main"})
    before = path.read_bytes()
    head = git_repository.git_output(repo, "rev-parse", "HEAD")
    code, result, _stderr = _invoke(capsys, "delete", "--session-id", "lane-test-session", "--lane", "lane-01")
    assert code == 1
    assert not result["removed"]
    assert "主・呼出元・統合先のworktree" in result["retained"][0]["reason"]
    assert path.read_bytes() == before
    assert git_repository.git_output(repo, "rev-parse", "refs/heads/main") == head


_ADOPTED = "20261024-000000-001.md"
_REJECTED = "20261024-000000-002.md"
_RETURNED = "20261024-000000-003.md"


def _notes_commit(notes: pathlib.Path, subject: str, at: int) -> None:
    git_repository.run_git(notes, "add", "-A")
    stamp = {"GIT_AUTHOR_DATE": f"@{at}", "GIT_COMMITTER_DATE": f"@{at}"}
    subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", subject], cwd=notes, check=True, env={**os.environ, **stamp})


def _settle_later(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    states: dict[str, str],
    *,
    selection: bool,
) -> tuple[pathlib.Path, dict[str, Any], pathlib.Path, pathlib.Path]:
    """統合入力で採否を省いた割当のWIを、最終化の後に別の入口で`states`の状態にしたレーンを作る。

    private-notesはGitで、各WIは処理の回の着手（`chore: start processing`）を1000秒前にcommitしてある。 pyfltr: allow-comment
    """
    repo, record, worktree, _head = _finalize_lane_for_cleanup(
        tmp_path, monkeypatch, capsys, feature_name="feature.txt", feature_text="統合済みの成果"
    )
    notes = tmp_path / "notes"
    git_repository.run_git(notes, "init", "-q", "-b", "main")
    now = int(time.time())
    for name in states:
        wi_entry_files.entry_path(notes, name).write_text(
            f"---\ntype: awi\nstate: processing\nsource: test\ntarget_repo: github.com/test/repo\n---\n\n# {name}\n",
            encoding="utf-8",
        )
    _notes_commit(notes, f"chore: start processing {len(states)} entries", now - 1000)
    subjects = {"adopted": "chore: process 1 entry (adopted)", "rejected": "chore: process 1 entry (rejected)"}
    for offset, (name, state) in enumerate(states.items()):
        if state == "processing":
            continue
        path = wi_entry_files.entry_path(notes, name)
        path.write_text(path.read_text(encoding="utf-8").replace("state: processing", f"state: {state}"), encoding="utf-8")
        _notes_commit(notes, subjects.get(state, "chore: return 1 entry to inbox"), now - 500 + offset)
    path = pathlib.Path(record["record_path"])
    stored = json.loads(path.read_text(encoding="utf-8"))
    if selection:
        selected = pathlib.Path(stored["selection_file"])
        document = yaml.safe_load(selected.read_text(encoding="utf-8"))
        document["選定"] += [{"WI": name, "レーン": "lane-01", "統合状態": "未統合"} for name in states]
        selected.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    else:
        stored.update(selection_file=None, wis=sorted({*stored["wis"], *states}), processed_wis=stored["wis"])
        path.write_text(json.dumps(stored, ensure_ascii=False), encoding="utf-8")
    assert not lane_records.allocation(json.loads(path.read_text(encoding="utf-8")))["integrated"]
    return repo, record, worktree, notes


def _entries(notes: pathlib.Path) -> dict[str, str]:
    return {path.name: path.read_text(encoding="utf-8") for path in sorted(notes.rglob("2026*.md"))}


@pytest.mark.parametrize("selection", (True, False), ids=("選定原本あり", "選定原本なし"))
def test_delete_collects_finalized_lane_whose_omitted_wis_were_decided_later(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    idle_lane: None,
    selection: bool,
) -> None:
    """統合入力で採否を省いた2件を後から採用・不採用にしたレーンを、強制なしの回収が片付け、採否を保つ。

    pyfltr: allow-comment
    """
    repo, record, worktree, notes = _settle_later(
        tmp_path, monkeypatch, capsys, {_ADOPTED: "adopted", _REJECTED: "rejected"}, selection=selection
    )
    before = _entries(notes)

    code, deleted, stderr = _invoke(capsys, "delete", "--lane", "lane-01")

    assert code == 0, stderr
    assert deleted["removed"] == ["lane-01"]
    assert not pathlib.Path(record["record_path"]).exists()
    assert not worktree.exists()
    assert record["branch"] not in git_repository.git_output(repo, "branch", "--format=%(refname:short)").splitlines()
    assert _entries(notes) == before, "回収はWIの状態を書き換えない"


@pytest.mark.parametrize("selection", (True, False), ids=("選定原本あり", "選定原本なし"))
def test_delete_collects_lane_mixing_decided_and_explicitly_returned_wis(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    idle_lane: None,
    selection: bool,
) -> None:
    _repo, record, _worktree, notes = _settle_later(
        tmp_path, monkeypatch, capsys, {_ADOPTED: "adopted", _RETURNED: "inbox"}, selection=selection
    )
    assert lane_records.record_returns({_RETURNED}, time.time()) == ["lane-01"]
    before = _entries(notes)

    code, deleted, stderr = _invoke(capsys, "delete", "--lane", "lane-01")

    assert code == 0, stderr
    assert deleted["removed"] == ["lane-01"]
    assert not pathlib.Path(record["record_path"]).exists()
    assert _entries(notes) == before
    assert "state: inbox" in before[_RETURNED], "返したWIはinboxのまま別のレーンで着手できる"


def _return_from_processing(notes: pathlib.Path, entry: str, how: str) -> list[str]:
    now = datetime.datetime.now()
    if how == "Web":
        return wi_operations.Operations(notes).transition("return-to-inbox", [entry])
    if how == "個別":
        return awi_mutations.transition_entries(notes, action="return-to-inbox", filenames=[entry], now=now, skip_push=True)
    path = wi_entry_files.entry_path(notes, entry)
    with git_sync_lock.repo_lock(notes):
        return wi_transitions.apply_bulk_transition(
            notes,
            [(path, entry, "", "processing", None)],
            action="return-to-inbox",
            target_repo=[],
            now=now,
            note=None,
            commit=None,
            cooldown=None,
            local_worktree=None,
            skip_push=True,
            inbox_with_commit=[],
        )


@pytest.mark.parametrize("how", ("Web", "個別", "一括"))
def test_delete_collects_lane_after_return_from_any_entry_point(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], idle_lane: None, how: str
) -> None:
    """Web・個別・一括のどの差し戻しも共通の遷移で返却を残し、WIをinboxのまま通常の回収を通す。  pyfltr: allow-comment"""
    _repo, record, _worktree, notes = _settle_later(
        tmp_path, monkeypatch, capsys, {_ADOPTED: "adopted", _RETURNED: "processing"}, selection=False
    )

    assert _return_from_processing(notes, _RETURNED, how) == [_RETURNED]
    stored = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))
    assert [entry["wi"] for entry in stored[lane_records.RETURNED_KEY]] == [_RETURNED]

    code, deleted, stderr = _invoke(capsys, "delete", "--lane", "lane-01")

    assert code == 0, stderr
    assert deleted["removed"] == ["lane-01"]
    assert "state: inbox" in wi_entry_files.entry_path(notes, _RETURNED).read_text(encoding="utf-8")


def test_edit_after_return_keeps_the_return_as_the_last_transition(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], idle_lane: None
) -> None:
    """差し戻しの後の内容の編集は状態遷移でないため、返却を処置済みに数えたまま通常の回収を通す。  pyfltr: allow-comment"""
    _repo, record, _worktree, notes = _settle_later(
        tmp_path, monkeypatch, capsys, {_ADOPTED: "adopted", _RETURNED: "inbox"}, selection=False
    )
    lane_records.record_returns({_RETURNED}, time.time())
    path = wi_entry_files.entry_path(notes, _RETURNED)
    path.write_text(path.read_text(encoding="utf-8") + "\n追記\n", encoding="utf-8")
    _notes_commit(notes, "chore: edit wi item", int(time.time()))

    code, deleted, stderr = _invoke(capsys, "delete", "--lane", "lane-01")

    assert code == 0, stderr
    assert deleted["removed"] == ["lane-01"]
    assert not pathlib.Path(record["record_path"]).exists()


def test_reopening_a_decided_wi_is_not_recorded_as_a_return(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], idle_lane: None
) -> None:
    """採否済みのWIをinboxへ再オープンしても、レーンからの返却に数えず回収を保持する。  pyfltr: allow-comment"""
    _repo, record, worktree, notes = _settle_later(
        tmp_path, monkeypatch, capsys, {_ADOPTED: "adopted", _REJECTED: "rejected"}, selection=False
    )

    assert wi_operations.Operations(notes).transition("return-to-inbox", [_ADOPTED], state="adopted") == [_ADOPTED]

    assert lane_records.RETURNED_KEY not in json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))
    code, held, stderr = _invoke(capsys, "delete", "--lane", "lane-01")
    assert code == 1, stderr
    assert _ADOPTED in held["retained"][0]["reason"]
    assert worktree.exists()


def test_reopen_and_new_work_after_final_judgement_are_refused_by_git(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], idle_lane: None
) -> None:
    """最終判定と除去の間に再オープンして作業ツリーへ書いても、強制しない除去をGitが拒み、成果を消さない。

    pyfltr: allow-comment
    """
    _repo, record, worktree, notes = _settle_later(
        tmp_path, monkeypatch, capsys, {_ADOPTED: "adopted", _REJECTED: "rejected"}, selection=False
    )
    original = lane_worktree_cleanup.remove_registered_worktree
    marker = worktree / "resumed.txt"

    def reopen_then_remove(*args: Any, **kwargs: Any) -> None:
        wi_operations.Operations(notes).transition("return-to-inbox", [_ADOPTED], state="adopted")
        marker.write_text("再開後の作業", encoding="utf-8")
        original(*args, **kwargs)

    monkeypatch.setattr(lane_worktree_cleanup, "remove_registered_worktree", reopen_then_remove)

    code, held, stderr = _invoke(capsys, "delete", "--lane", "lane-01")

    assert code == 1, stderr
    assert held["retained"]
    assert marker.read_text(encoding="utf-8") == "再開後の作業"
    assert pathlib.Path(record["record_path"]).exists()


@pytest.mark.parametrize("selection", (True, False), ids=("選定原本あり", "選定原本なし"))
@pytest.mark.parametrize("returned", (True, False), ids=("返却を含む", "採否だけ"))
@pytest.mark.parametrize("change", ("tracked", "untracked"))
def test_delete_keeps_settled_later_lane_with_uncommitted_changes(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    idle_lane: None,
    selection: bool,
    returned: bool,
    change: str,
) -> None:
    """後からの採否か返却で処置を確かめた割当でも、統合で取り込んでいない未commit・未追跡の変更は消さずに保持する。

    pyfltr: allow-comment
    """
    other = _RETURNED if returned else _REJECTED
    _repo, record, worktree, _notes = _settle_later(
        tmp_path, monkeypatch, capsys, {_ADOPTED: "adopted", other: "inbox" if returned else "rejected"}, selection=selection
    )
    if returned:
        assert lane_records.record_returns({_RETURNED}, time.time()) == ["lane-01"]
    if change == "tracked":
        marker = worktree / "feature.txt"
        git_repository.run_git(worktree, "ls-files", "--error-unmatch", marker.name)
        marker.write_text(marker.read_text(encoding="utf-8") + "未commitの追記\n", encoding="utf-8")
        expected_status = f" M {marker.name}"
    else:
        marker = worktree / "untracked.txt"
        assert not marker.exists()
        marker.write_text("未追跡の追記", encoding="utf-8")
        expected_status = f"?? {marker.name}"
    assert git_repository.run_git(worktree, "status", "--porcelain=v1").stdout.splitlines() == [expected_status]

    code, held, stderr = _invoke(capsys, "delete", "--lane", "lane-01")

    assert code == 1, stderr
    assert held["retained"] and "未commitまたは未追跡の変更がある" in held["retained"][0]["reason"]
    assert marker.exists()
    assert pathlib.Path(record["record_path"]).exists()


@pytest.mark.parametrize(
    "case",
    (
        "返却の記録なし",
        "返却の後に着手し直した",
        "同じ秒に着手し直して保留から戻した",
        "元のレーンにだけ成果がある",
        "WIを読めない",
    ),
)
def test_delete_keeps_lane_whose_returned_wi_is_not_proven_settled(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], idle_lane: None, case: str
) -> None:
    """返却の根拠が無い、古い、成果が元のレーンにだけ残る、状態を読めないinboxのWIがあれば、従来どおり保持する。

    pyfltr: allow-comment
    """
    _repo, record, worktree, notes = _settle_later(
        tmp_path, monkeypatch, capsys, {_ADOPTED: "adopted", _RETURNED: "inbox"}, selection=False
    )
    at = int(time.time())
    if case != "返却の記録なし":
        # 着手と差し戻しのcommitを置いてから返却を記録し、後続のcommitと同じ秒（小数秒は後）にする。  # pyfltr: allow-comment
        path = wi_entry_files.entry_path(notes, _RETURNED)
        for subject in ("chore: start processing 1 entry", "chore: return 1 entry to inbox"):
            path.write_text(path.read_text(encoding="utf-8") + f"\n{subject}\n", encoding="utf-8")
            _notes_commit(notes, subject, at)
        assert lane_records.record_returns({_RETURNED}, at + 0.9) == ["lane-01"]
    if case == "返却の後に着手し直した":
        path = wi_entry_files.entry_path(notes, _RETURNED)
        path.write_text(path.read_text(encoding="utf-8") + "\n再着手\n", encoding="utf-8")
        _notes_commit(notes, "chore: start processing 1 entry", at)
    elif case == "同じ秒に着手し直して保留から戻した":
        # 再着手・保留・保留解除を返却と同じ秒にし、時刻でなく遷移の通し番号で見分ける。  # pyfltr: allow-comment
        path = wi_entry_files.entry_path(notes, _RETURNED)
        for subject in ("chore: start processing 1 entry", "chore: hold 1 entry", "chore: unhold 1 entry"):
            path.write_text(path.read_text(encoding="utf-8") + f"\n{subject}\n", encoding="utf-8")
            _notes_commit(notes, subject, at)
    elif case == "元のレーンにだけ成果がある":
        (worktree / "later.txt").write_text("返したWIの未統合の成果", encoding="utf-8")
        git_repository.commit_all(worktree, "統合後の追加成果")
    elif case == "WIを読めない":
        wi_entry_files.entry_path(notes, _RETURNED).unlink()

    code, held, stderr = _invoke(capsys, "delete", "--lane", "lane-01")

    assert code == 1, stderr
    assert held["retained"]
    assert pathlib.Path(record["record_path"]).exists()
    assert worktree.exists()
    if case != "元のレーンにだけ成果がある":
        assert _RETURNED in held["retained"][0]["reason"]
        assert _ADOPTED not in held["retained"][0]["reason"], "採否済みのWIは未処置に挙げない"


def test_return_on_another_host_after_restart_does_not_reuse_the_old_return(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], idle_lane: None
) -> None:
    """返却の後に再着手し、別ホスト（この登録を持たない）で再び差し戻したWIを、古い返却の記録で回収しない。

    2026-12-10の実行レビューの再現（件名の並びだけで判定した版は終了0で作業ツリーを消した）。 pyfltr: allow-comment
    """
    _repo, record, worktree, notes = _settle_later(
        tmp_path, monkeypatch, capsys, {_ADOPTED: "adopted", _RETURNED: "processing"}, selection=False
    )
    location = pathlib.Path(record["record_path"])

    def transition(action: str) -> list[str]:
        return wi_transitions.transition_entries(
            notes, action=action, filenames=[_RETURNED], now=datetime.datetime.now(datetime.UTC), skip_push=True
        )

    assert transition("return-to-inbox") == [_RETURNED]
    original = json.loads(location.read_text(encoding="utf-8"))[lane_records.RETURNED_KEY]
    assert transition("start-processing") == [_RETURNED]
    with monkeypatch.context() as remote:
        remote.setattr(lane_records, "list_resources", lambda: {"records": []})
        assert transition("return-to-inbox") == [_RETURNED]
    assert json.loads(location.read_text(encoding="utf-8"))[lane_records.RETURNED_KEY] == original

    code, held, stderr = _invoke(capsys, "delete", "--lane", "lane-01")

    assert (code, worktree.exists()) == (1, True), (held, stderr)
    assert _RETURNED in held["retained"][0]["reason"]


def test_owner_update_before_the_return_does_not_cancel_it(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], idle_lane: None
) -> None:
    """状態を変えない所有者の更新のcommitを挟んでも、同じ着手からの差し戻しで通常の回収ができる。  pyfltr: allow-comment"""
    _repo, _record, worktree, notes = _settle_later(
        tmp_path, monkeypatch, capsys, {_ADOPTED: "adopted", _RETURNED: "processing"}, selection=False
    )
    path = wi_entry_files.entry_path(notes, _RETURNED)
    path.write_text(path.read_text(encoding="utf-8") + "\n所有者の更新\n", encoding="utf-8")
    _notes_commit(notes, "chore: update 1 processing owner(s)", int(time.time()))
    assert wi_transitions.transition_entries(
        notes, action="return-to-inbox", filenames=[_RETURNED], now=datetime.datetime.now(datetime.UTC), skip_push=True
    ) == [_RETURNED]

    code, result, stderr = _invoke(capsys, "delete", "--lane", "lane-01")

    assert (code, worktree.exists()) == (0, False), (result, stderr)


@pytest.mark.parametrize("failure", ("timeout", "nonzero"))
def test_history_read_failure_after_the_return_warns_and_keeps_the_return(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], idle_lane: None, failure: str
) -> None:
    """差し戻しのcommitの後に履歴を読めなくても差し戻しは成功のまま、記録できなかったと警告する。  pyfltr: allow-comment"""
    _repo, _record, worktree, notes = _settle_later(
        tmp_path, monkeypatch, capsys, {_ADOPTED: "adopted", _RETURNED: "processing"}, selection=False
    )
    original = git_command.run

    def fail_history(args: list[str], *rest: Any, **kwargs: Any) -> Any:
        if args[0] == "log" and "--format=%x1e%s" in args:
            if failure == "timeout":
                raise subprocess.TimeoutExpired(args, 10)
            return subprocess.CompletedProcess(args, 128, "", "fatal: could not read history")
        return original(args, *rest, **kwargs)

    with monkeypatch.context() as broken:
        broken.setattr(git_command, "run", fail_history)
        result = wi_transitions.transition_entries(
            notes, action="return-to-inbox", filenames=[_RETURNED], now=datetime.datetime.now(datetime.UTC), skip_push=True
        )

    assert result == [_RETURNED]
    assert "state: inbox" in wi_entry_files.entry_path(notes, _RETURNED).read_text(encoding="utf-8")
    assert "返却として残せなかった" in capsys.readouterr().err
    code, _held, stderr = _invoke(capsys, "delete", "--lane", "lane-01")
    assert (code, worktree.exists()) == (1, True), stderr


def test_delete_keeps_finalized_lane_with_omitted_wi_still_undecided(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], idle_lane: None
) -> None:
    """最終化と統合入力の省略だけでは回収を許さない。  pyfltr: allow-comment"""
    _repo, record, _worktree, _notes = _settle_later(tmp_path, monkeypatch, capsys, {_ADOPTED: "processing"}, selection=False)
    monkeypatch.setattr(lane_records, "processing_wis", lambda _record: [])

    code, held, stderr = _invoke(capsys, "delete", "--lane", "lane-01")

    assert code == 1, stderr
    assert _ADOPTED in held["retained"][0]["reason"]
    assert pathlib.Path(record["record_path"]).exists()
