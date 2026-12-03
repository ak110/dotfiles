"""laneの契約を検証する。"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import shlex
import shutil
import subprocess
import sys

import pytest
import yaml

from agent_toolkit._agents_server import mcp_tools, progress_evidence
from agent_toolkit._agents_server.launch_requests_materials import prepare_lane_owner_inputs
from agent_toolkit._atk import lane, lane_activity, lane_create, lane_records, managed_temp, run_script
from agent_toolkit._common import session_registry, task_documents
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.agents_server_support import _manager_with_fake, _recording_candidates
from agent_toolkit._testing.lane_integration_support import (
    _cleanup_integration_manifest,
    _integration_args,
    _integration_selection,
    prepare_lane_verification,
)
from agent_toolkit._testing.lane_support import _create, _create_args, _create_in, _fixed, _invoke, _selection

__all__ = ["prepare_lane_verification"]


@pytest.mark.cpu_limit(
    3.5, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有thread合計CPUのLinux観測最大1.766秒。"
)
def test_create_reuses_integrated_resources_then_delete_removes_only_owned_lane(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, selected, first = _create(tmp_path, monkeypatch, capsys)
    assert first["worktree"] == str(_fixed(repo, "lane-01")) and first["managed_temp"] is None

    assert not git_repository.git_output(repo, "status", "--porcelain=v1", "--untracked-files=all")
    foreign = tmp_path / "foreign-worktree"
    git_repository.run_git(repo, "worktree", "add", "-b", "foreign-branch", str(foreign))
    code, reused, stderr = _invoke(
        capsys,
        *_create_args(repo, selected),
    )
    assert code == 0, stderr
    assert reused["reused"] and reused["worktree"] == first["worktree"]
    code, deleted, stderr = _invoke(capsys, "delete")
    assert code == 0, stderr
    assert deleted["removed"] == ["lane-01"] and not deleted["retained"]
    assert not pathlib.Path(first["worktree"]).exists()
    assert not pathlib.Path(first["record_path"]).exists()
    assert foreign.is_dir() and repo.is_dir() and selected.is_file()
    branches = git_repository.git_output(repo, "branch", "--format=%(refname:short)").splitlines()
    assert first["branch"] not in branches and "foreign-branch" in branches
    assert pathlib.Path(deleted["result_path"]).is_file()
    code, listed, stderr = _invoke(capsys, "delete", "--list")
    assert code == 0, stderr
    assert not listed["records"] and listed["results"][0]["record"]["removed"] == ["lane-01"]
    code, repeated, _stderr = _invoke(capsys, "delete")
    assert code == 0 and not repeated["removed"]
    assert repeated["result_path"] != deleted["result_path"]
    assert json.loads(pathlib.Path(deleted["result_path"]).read_text(encoding="utf-8"))["removed"] == ["lane-01"]


@pytest.mark.cpu_limit(
    4.0, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有thread合計CPUのLinux観測最大2.137秒。"
)
@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_reopen_existing_wi_refreshes_same_lane_and_finalizes_again(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    first_time = "2000-01-01T00:00:00+00:00"
    next_time = "2000-01-02T00:00:00+00:00"
    monkeypatch.setattr(lane_create, "_initial_launch_time", lambda: first_time)
    repo, selected, record = _create(tmp_path, monkeypatch, capsys, "--prepare-launch")
    assert record["lane_started_at"] == first_time

    launch_input = {
        "担当種別": "レーン担当",
        "所有登録": record["record_path"],
        "書込担当一覧": "[]",
        "レーン識別子": record["lane"],
        "統合先worktree": str(repo),
        "統合先branch": record["base_branch"],
    }
    role = pathlib.Path("exec.subagent.md")
    handoff = tmp_path / "handoff.md"
    handoff.write_text("# 交代対照\n", encoding="utf-8")
    launch_input["引き継ぎ記録先"] = str(handoff)
    launch_input["選定結果の出力先ファイル"] = str(selected)
    worktree = pathlib.Path(record["worktree"])
    _recording_candidates(monkeypatch)

    async with _manager_with_fake("codex") as (manager, _):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)

        async def delivered_by_separate_start() -> tuple[str, dict[str, str]]:
            started = await mcp_tools.start(str(worktree), subagent_md_path="exec", extra_params=launch_input)
            session = manager.sessions[started["session_id"]]
            assert session.start_request is not None
            delivered = task_documents.task_prompt_inputs(session.start_request.prompt)
            assert delivered["レーン開始時刻"] == first_time
            return session.session_id, delivered

        first_session, first_inputs = await delivered_by_separate_start()
        foreign = git_repository.init_repository(tmp_path / "foreign", initial_branch="main", commit_message="別リポジトリ")
        record_path = pathlib.Path(record["record_path"])
        before_reject = record_path.read_bytes()
        with pytest.raises(ActionableError, match="Git共通ディレクトリ・統合先branchと一致しない"):
            prepare_lane_owner_inputs(role, {**launch_input, "統合先worktree": str(foreign)})
        assert record_path.read_bytes() == before_reject
        monkeypatch.setattr(lane_create, "_initial_launch_time", lambda: next_time)
        code, restarted, stderr = _invoke(capsys, *_create_args(repo, selected), "--prepare-launch")
        assert code == 0 and restarted["lane_started_at"] == first_time, stderr
        assert prepare_lane_owner_inputs(role, launch_input)["レーン開始時刻"] == first_time
        _integration_selection(selected, monkeypatch, repo)
        manifest = _cleanup_integration_manifest(tmp_path, handoff_text="再開の証拠")
        resumed_session, delivered = await delivered_by_separate_start()
        assert resumed_session != first_session
        info = session_registry.ResumeInfo(
            engine="codex",
            cwd=str(worktree),
            model=None,
            effort=None,
            model_type=None,
            launch_kind="delegate",
            turn_seq=1,
            status="running",
        )

        def check_progress(inputs: dict[str, str]) -> None:
            evidence = progress_evidence._current_lane(
                info, inputs, tmp_path, lambda _root, path: yaml.safe_load(pathlib.Path(path).read_bytes())
            )
            assert evidence is not None
            assert evidence.selected_by == {"20261023-000000-001.md": datetime.datetime.fromisoformat(first_time).timestamp()}

        check_progress(first_inputs)
        check_progress(delivered)
        manifest_value = json.loads(manifest.read_text(encoding="utf-8"))
        manifest_value["lane_started_at"] = delivered["レーン開始時刻"]
        manifest.write_text(json.dumps(manifest_value), encoding="utf-8")
        (worktree / "first").write_text("最初の成果", encoding="utf-8")
        first = git_repository.commit_all(worktree, "最初の成果")
        code, initial, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, first))
        assert code == 0 and initial["phase"] == "finalized", stderr
        original = yaml.safe_load(selected.read_text(encoding="utf-8"))["初回配分"]
        (repo / "other-lane").write_text("他レーンの成果", encoding="utf-8")
        advanced = git_repository.commit_all(repo, "他レーンの成果")
        args = [str(selected), "--reopen-wi", "20261023-000000-001.md", "--output", str(selected), "--work-dir", str(repo)]
        assert run_script.dispatch(argparse.Namespace(script_name="pick-wi-check", script_args=args)) == 0
        capsys.readouterr()
        code, reused, stderr = _invoke(capsys, *_create_args(repo, selected), "--prepare-launch")
        assert reused["lane_started_at"] == first_time
        assert prepare_lane_owner_inputs(role, launch_input)["レーン開始時刻"] == first_time
        assert code == 0 and reused["worktree"] == record["worktree"] and reused["branch"] == record["branch"], stderr
        assert git_repository.git_output(worktree, "rev-parse", "HEAD") == advanced
        assert (worktree / "other-lane").read_text(encoding="utf-8") == "他レーンの成果"
        integration_session, integrated_inputs = await delivered_by_separate_start()
        assert integration_session not in {first_session, resumed_session}
        check_progress(integrated_inputs)
        manifest_value["lane_started_at"] = integrated_inputs["レーン開始時刻"]
        manifest.write_text(json.dumps(manifest_value), encoding="utf-8")
        (worktree / "second").write_text("再開後の成果", encoding="utf-8")
        second = git_repository.commit_all(worktree, "再開後の成果")
        code, final, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, second))
        assert code == 0 and final["phase"] == "finalized" and final["integrated_head"] == second, stderr
        values = final["finalization_values"]
        elapsed = datetime.datetime.fromisoformat(values["completed_at"]) - datetime.datetime.fromisoformat(first_time)
        assert int(values["lane_seconds"]) == int(elapsed.total_seconds())
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == second
        document = yaml.safe_load(selected.read_text(encoding="utf-8"))
        assert document["初回配分"] == original and document["レーンの所要時間"][0]["統合状態"] == "統合済み"

        assert run_script.dispatch(argparse.Namespace(script_name="pick-wi-check", script_args=args)) == 0
        capsys.readouterr()
        code, repeated, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, second))
        assert code == 0 and repeated["phase"] == "finalized", stderr
        assert yaml.safe_load(selected.read_text(encoding="utf-8"))["レーンの所要時間"][0]["統合状態"] == "統合済み"

        another_selection = tmp_path / "another-selection.yaml"
        _selection(another_selection, integrated=False)
        code, next_run, stderr = _invoke(capsys, *_create_args(repo, another_selection), "--prepare-launch")
        assert code == 0 and next_run["lane_started_at"] == next_time, stderr
        assert prepare_lane_owner_inputs(role, launch_input)["レーン開始時刻"] == next_time


@pytest.mark.parametrize("unmerged", [None, "commit", "worktree"])
@pytest.mark.cpu_limit(3.5, reason="マージなしの最終化から再開まで、実Gitで履歴と未保存成果を照合する。")
def test_reopen_after_no_merge_preserves_unmerged_work(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], unmerged: str | None
) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    original = git_repository.git_output(worktree, "rev-parse", "HEAD")
    (repo / "accepted.txt").write_text("統合先で保存済み", encoding="utf-8")
    accepted = git_repository.commit_all(repo, "統合先に先行成果を保存")
    manifest = _cleanup_integration_manifest(tmp_path, handoff_text="追加差分なし")
    code, finalized, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, original), "--no-merge")
    assert code == 0 and finalized["phase"] == "finalized" and finalized["integrated_head"] == accepted, stderr
    assert git_repository.git_output(worktree, "rev-parse", "HEAD") == original != accepted

    (repo / "later.txt").write_text("他レーンの後続成果", encoding="utf-8")
    advanced = git_repository.commit_all(repo, "統合先をさらに進める")
    assert (
        run_script.dispatch(
            argparse.Namespace(
                script_name="pick-wi-check",
                script_args=[
                    str(selected),
                    "--reopen-wi",
                    "20261023-000000-001.md",
                    "--output",
                    str(selected),
                    "--work-dir",
                    str(repo),
                ],
            )
        )
        == 0
    )
    capsys.readouterr()
    local_file = worktree / "local.txt"
    local_head = original
    if unmerged:
        local_file.write_text("レーンにのみある成果", encoding="utf-8")
        if unmerged == "commit":
            local_head = git_repository.commit_all(worktree, "レーン固有の成果")

    code, reused, stderr = _invoke(capsys, *_create_args(repo, selected))
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == advanced
    if unmerged:
        assert code == 2, stderr
        assert git_repository.git_output(worktree, "rev-parse", "HEAD") == local_head
        assert local_file.read_text(encoding="utf-8") == "レーンにのみある成果"
    else:
        assert code == 0 and reused["reused"] and reused["worktree"] == str(worktree), stderr
        assert git_repository.git_output(worktree, "rev-parse", "HEAD") == advanced
        assert (worktree / "later.txt").read_text(encoding="utf-8") == "他レーンの後続成果"


@pytest.mark.cpu_limit(
    2.0, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有thread合計CPUのLinux観測最大0.881秒。"
)
def test_fixed_creation_reclaims_missing_previous_resource(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    shutil.rmtree(record["worktree"])

    code, created, stderr = _create_in(capsys, monkeypatch, "next-session", repo, selected)

    assert "を実行できない" not in stderr
    assert code == 0, stderr
    assert created["session_id"] == "next-session"
    assert created["worktree"] == record["worktree"]
    assert not pathlib.Path(record["record_path"]).exists()


@pytest.mark.cpu_limit(
    1.5,
    reason=(
        "実Gitの登録だけ残したworktree消失を、同じ登録の再利用拒否と回復案内で検収する。"
        "同じ実Git資源群の所有CPU観測と起動数から有限上限を設定する。"
    ),
)
def test_reuse_rejects_record_whose_worktree_is_missing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    shutil.rmtree(record["worktree"])
    monkeypatch.setenv(lane.SESSION_ENV, "next-session")

    code, _created, stderr = _invoke(capsys, *_create_args(repo, selected), "--reuse-record", record["record_path"])

    assert "を実行できない" not in stderr
    assert code == 2
    assert "再利用元のworktreeが無い" in stderr
    assert "atk lane delete --session-id lane-test-session" in stderr


@pytest.mark.parametrize("phase", ["create", "prepare"])
@pytest.mark.cpu_limit(
    3.5, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有thread合計CPUのLinux観測最大1.905秒。"
)
def test_failed_preparation_recovers_using_the_same_registered_resource(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], phase: str
) -> None:
    """作成前と環境準備の失敗を登録へ残し、入力を是正して同じ資源から再開する。"""
    monkeypatch.setenv(lane.SESSION_ENV, "preparation-session")
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="基準")
    selected, commands = tmp_path / "selection.yaml", tmp_path / "commands.json"
    _selection(selected)
    commands.write_text(json.dumps({phase: [sys.executable, "-c", "raise SystemExit(3)"]}), encoding="utf-8")
    args = (*_create_args(repo, selected), "--commands-file", str(commands))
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
    code, deleted, stderr = _invoke(capsys, "delete")
    assert code == 0, stderr
    assert deleted["removed"] == ["lane-01"]


@pytest.mark.cpu_limit(
    5.0, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有thread合計CPUのLinux観測最大2.653秒。"
)
def test_interrupted_lane_can_transfer_to_new_session_without_losing_uncommitted_work(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, selected, original = _create(tmp_path, monkeypatch, capsys)
    unfinished = pathlib.Path(original["worktree"]) / "unfinished.txt"
    unfinished.write_text("再開する成果", encoding="utf-8")
    monkeypatch.setenv(lane.SESSION_ENV, "resumed-session")
    code, resumed, stderr = _invoke(capsys, *_create_args(repo, selected), "--reuse-record", original["record_path"])
    assert code == 0, stderr
    assert resumed["session_id"] == "resumed-session" and resumed["worktree"] == original["worktree"]
    assert unfinished.read_text(encoding="utf-8") == "再開する成果"
    assert not pathlib.Path(original["record_path"]).exists()
    assert pathlib.Path(resumed["record_path"]).is_file()
    code, held, _stderr = _invoke(capsys, "delete")
    assert code == 1 and held["retained"]
    git_repository.commit_all(pathlib.Path(resumed["worktree"]), "再開した成果")
    git_repository.run_git(repo, "merge", "--ff-only", resumed["branch"])
    code, deleted, stderr = _invoke(capsys, "delete")
    assert code == 0, stderr
    assert deleted["removed"] == ["lane-01"]


@pytest.mark.cpu_limit(
    8.0, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有thread合計CPUのLinux観測最大4.279秒。"
)
def test_fixed_placement_is_shared_across_sessions_callers_and_recreation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    other = git_repository.init_repository(tmp_path / "other", initial_branch="main", commit_message="初期状態")
    selected = tmp_path / "selection.yaml"
    _selection(selected)

    caller = repo / ".claude" / "worktrees" / "process-loop"
    git_repository.run_git(repo, "worktree", "add", "-b", "process-loop", str(caller))
    observed: list[str] = []
    for session_id, origin in (("session-a", repo), ("session-b", caller), ("session-c", repo)):
        code, created, stderr = _create_in(capsys, monkeypatch, session_id, origin, selected)
        assert code == 0, stderr
        assert not created["reused"] and created["session_id"] == session_id
        observed.append(created["worktree"])
        if session_id == "session-a":
            code, deleted, stderr = _invoke(capsys, "delete")
            assert code == 0 and deleted["removed"] == ["lane-01"], stderr

    assert observed == [str(_fixed(repo, "lane-01"))] * 3
    code, listed, stderr = _invoke(capsys, "delete", "--list")
    assert code == 0, stderr
    owners = {entry["record"]["session_id"] for entry in listed["records"]}
    assert owners == {"session-c"}
    code, second, stderr = _create_in(capsys, monkeypatch, "session-c", caller, selected, lane_id="lane-02")
    assert code == 0, stderr
    code, foreign, stderr = _create_in(capsys, monkeypatch, "session-other", other, selected)
    assert code == 0, stderr
    assert second["worktree"] == str(_fixed(repo, "lane-02"))
    assert foreign["worktree"] == str(_fixed(other, "lane-01"))
    assert len({observed[0], second["worktree"], foreign["worktree"]}) == 3

    assert not (caller / ".claude" / "worktrees").exists()


@pytest.mark.parametrize("condition", ["dirty", "unintegrated", "active-session"])
@pytest.mark.cpu_limit(
    2.5, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有thread合計CPUのLinux観測最大1.122秒。"
)
def test_fixed_placement_keeps_previous_unfinished_resource_and_returns_recovery(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], condition: str
) -> None:
    """固定作成先に残る未完了の前回資源を上書き・別パスへ回避せず、理由と回復操作を返して再開できる。"""
    repo, selected, original = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(original["worktree"])
    unfinished = worktree / "unfinished.txt"
    if condition == "dirty":
        unfinished.write_text("前回の成果", encoding="utf-8")
    elif condition == "unintegrated":
        _selection(selected, integrated=False)
    else:
        owner = session_registry.owner_process()
        assert owner is not None
        session_registry.publish(
            "child", state=session_registry.PublicationState.PENDING_RUNNING, cwd=str(worktree), processes=(owner,)
        )
    code, _result, stderr = _create_in(capsys, monkeypatch, "next-session", repo, selected)
    assert code == 2
    assert f"--reuse-record {original['record_path']}" in stderr
    assert "atk lane delete --session-id lane-test-session" in stderr
    assert pathlib.Path(original["record_path"]).is_file() and worktree.is_dir()
    if condition == "dirty":
        assert unfinished.read_text(encoding="utf-8") == "前回の成果"
    assert not (repo / ".claude" / "worktrees").exists() or sorted(
        path.name for path in (repo / ".claude" / "worktrees").iterdir()
    ) == ["process-wi-lane-01"]
    if condition == "active-session":
        return
    code, resumed, stderr = _create_in(
        capsys, monkeypatch, "next-session", repo, selected, "--reuse-record", original["record_path"]
    )
    assert code == 0, stderr
    assert resumed["worktree"] == original["worktree"] and resumed["session_id"] == "next-session"


@pytest.mark.cpu_limit(
    6.0, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有thread合計CPUのLinux観測最大3.193秒。"
)
def test_project_create_procedure_receives_the_fixed_placement(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    selected = tmp_path / "selection.yaml"
    _selection(selected)
    commands = tmp_path / "commands.json"
    commands.write_text(
        json.dumps({"create": ["git", "-C", "{repo}", "worktree", "add", "--detach", "{worktree}"]}), encoding="utf-8"
    )
    for session_id in ("session-a", "session-b"):
        code, created, stderr = _create_in(capsys, monkeypatch, session_id, repo, selected, "--commands-file", str(commands))
        assert code == 0, stderr
        assert created["worktree"] == str(_fixed(repo, "lane-01"))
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
    selected = tmp_path / "selection.yaml"
    _selection(selected)
    unknown = _fixed(repo, "lane-01") / "unknown.txt"
    unknown.parent.mkdir(parents=True)
    unknown.write_text("所有不明", encoding="utf-8")
    code, _result, stderr = _create_in(capsys, monkeypatch, "session-a", repo, selected)
    assert code == 2 and "所有登録の無い資源" in stderr
    assert unknown.read_text(encoding="utf-8") == "所有不明"
    code, listed, stderr = _invoke(capsys, "delete", "--list")
    assert code == 0 and not listed["records"], stderr


@pytest.mark.cpu_limit(
    3.5, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有thread合計CPUのLinux観測最大1.916秒。"
)
def test_legacy_managed_temp_lane_is_resumed_and_cleaned_with_its_area(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    selected = tmp_path / "selection.yaml"
    _selection(selected)
    area = managed_temp.create_managed_temp("lane-01")
    code, legacy, stderr = _create_in(capsys, monkeypatch, "old-session", repo, selected, "--worktree", str(area / "wt"))
    assert code == 0, stderr
    # 移行前のcreateが保存した個別managed-tempの値を再現する。
    record_path = pathlib.Path(legacy["record_path"])
    stored = json.loads(record_path.read_text(encoding="utf-8"))
    record_path.write_text(json.dumps(dict(stored, managed_temp=str(area)), ensure_ascii=False) + "\n", encoding="utf-8")
    (pathlib.Path(legacy["worktree"]) / "unfinished.txt").write_text("旧配置の成果", encoding="utf-8")
    code, resumed, stderr = _create_in(capsys, monkeypatch, "new-session", repo, selected, "--reuse-record", str(record_path))
    assert code == 0, stderr
    assert resumed["worktree"] == legacy["worktree"] and resumed["managed_temp"] == str(area)
    git_repository.commit_all(pathlib.Path(resumed["worktree"]), "旧配置の成果")
    git_repository.run_git(repo, "merge", "--ff-only", resumed["branch"])
    code, deleted, stderr = _invoke(capsys, "delete")
    assert code == 0 and deleted["removed"] == ["lane-01"], stderr
    assert not area.exists()


@pytest.mark.parametrize("remove_exit_code", [0, 7])
@pytest.mark.parametrize("detached", [False, True])
@pytest.mark.cpu_limit(
    4.5, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有thread合計CPUのLinux観測最大2.323秒。"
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
        " pathlib.Path(sys.argv[1],'hook-result').write_text('hookの成果',encoding='utf-8')\n"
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
    git_repository.commit_all(repo, "hook設定を保存")
    selected = tmp_path / "selection.yaml"
    _selection(selected)
    code, record, stderr = _create_in(capsys, monkeypatch, "hook-owner", repo, selected)
    assert code == 0 and record["worktree"] == str(destination), stderr
    diagnostics = pathlib.Path(record["hook_diagnostics"]["WorktreeCreate"])
    assert diagnostics.parent == managed_temp.temp_root_path()
    observed = json.loads((diagnostics / "WorktreeCreate-0.json").read_text(encoding="utf-8"))
    assert observed["exit_code"] == 0 and observed["input"]["session_id"] == "hook-owner"
    assert git_repository.git_output(destination, "symbolic-ref", "--short", "HEAD") == record["branch"]
    assert git_repository.git_output(destination, "rev-parse", "HEAD") == record["initial_head"]
    assert (destination / "hook-result").read_text(encoding="utf-8") == "hookの成果"
    code, reused, stderr = _create_in(capsys, monkeypatch, "hook-owner", repo, selected)
    assert code == 0 and reused["reused"] and reused["worktree"] == str(destination), stderr
    assert reused["ready"] and reused["branch"] == record["branch"]
    _integration_selection(selected, monkeypatch, repo)
    head = git_repository.commit_all(destination, "hookの成果を保存")
    manifest = _cleanup_integration_manifest(tmp_path, handoff_text="検収済みhook成果")
    code, integrated, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head))
    assert code == 0 and integrated["phase"] == "finalized", stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == head
    assert (repo / "hook-result").read_text(encoding="utf-8") == "hookの成果"
    code, deleted, stderr = _invoke(capsys, "delete")
    assert code == 0 and deleted["removed"] == ["lane-01"], stderr
    assert not destination.exists() and not pathlib.Path(record["record_path"]).exists()
    assert (diagnostics / "WorktreeCreate-0.json").is_file()


@pytest.mark.parametrize("returned", ["main", "other", "other-detached"])
@pytest.mark.cpu_limit(
    3.0,
    reason=(
        "実hookから返る主作業先/別所有のworktreeで、履歴と未保存成果が変わらない境界を残す。"
        "同じ実Git資源群の所有CPU観測と起動数から有限上限を設定する。"
    ),
)
def test_hook_cannot_adopt_preexisting_worktree(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], returned: str
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="基準")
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
    git_repository.commit_all(repo, "ユーザーの開始版とhook設定")
    mode = ("--detach",) if returned == "other-detached" else ("-b", "other-owner")
    git_repository.run_git(repo, "worktree", "add", *mode, str(other))
    for tree in (repo, other):
        (tree / "user.txt").write_text("未commitのユーザー成果", encoding="utf-8")
        (tree / "untracked.txt").write_text("未追跡のユーザー成果", encoding="utf-8")
    process = session_registry.owner_process()
    assert process is not None
    session_registry.publish(
        "other-writer", state=session_registry.PublicationState.PENDING_RUNNING, cwd=str(other), processes=(process,)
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
    selected = tmp_path / "selection.yaml"
    _selection(selected)
    code, _result, _stderr = _create_in(capsys, monkeypatch, "new-hook-owner", repo, selected)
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
    monkeypatch.setattr(lane_activity, "process_activity", lambda _worktree: None)
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    target = tmp_path / "integration"
    git_repository.run_git(repo, "worktree", "add", "--detach", str(target))
    selected = tmp_path / "selection.yaml"
    _selection(selected)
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
    code, record, stderr = _create_in(capsys, monkeypatch, owner, target, selected, *extra)
    assert code == 0, stderr
    worktree = pathlib.Path(record["worktree"])
    record_path = pathlib.Path(record["record_path"])
    stored = json.loads(record_path.read_text(encoding="utf-8"))
    git_repository.run_git(repo, "worktree", "remove", str(target))
    if variant in {"absent", "implicit"}:
        git_repository.run_git(repo, "worktree", "remove", str(worktree))
        git_repository.run_git(repo, "branch", "-D", record["branch"])
    elif variant == "unmerged":
        git_repository.run_git(worktree, "commit", "--allow-empty", "-m", "残す未統合成果")
    elif variant == "dirty":
        (worktree / "notes.txt").write_text("残す変更", encoding="utf-8")
    elif variant == "busy":
        monkeypatch.setattr(lane_activity, "process_activity", lambda _worktree: "使用中の対照")
    elif variant == "replacement":
        git_repository.init_repository(target, initial_branch="main", commit_message="別リポジトリ")
    elif variant == "late-replacement":

        def replace_during_inspection(_worktree):
            git_repository.init_repository(target, initial_branch="main", commit_message="別リポジトリ")
            return None

        monkeypatch.setattr(lane_activity, "process_activity", replace_during_inspection)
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
            "unmerged": "含まれないcommit",
            "dirty": "未追跡",
            "busy": "使用中の対照",
            "replacement": "Git共通ディレクトリ",
            "late-replacement": "Git共通ディレクトリ",
            "unknown-common": "照会",
            "unreadable-registration": "worktreeの場所を読めない",
            "missing-base": "統合先branch",
            "custom-delete": "delete",
        }[variant]
        assert expected_reason in result["retained"][0]["reason"]
        assert record_path.read_bytes() == before
        assert worktree.exists() and record["branch"] in lane_records.branches(repo)
