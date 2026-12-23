from __future__ import annotations

import argparse
import datetime
import json
import pathlib

import pytest
import yaml

from agent_toolkit._agents_server import mcp_tools, progress_evidence
from agent_toolkit._agents_server.launch_requests_materials import prepare_lane_owner_inputs
from agent_toolkit._atk import lane_create, lane_records, run_script
from agent_toolkit._common import session_registry, task_documents
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import git_repository, manager_conversation
from agent_toolkit._testing.agents_server_support import _manager_with_fake, _recording_candidates
from agent_toolkit._testing.lane_integration_support import (
    _cleanup_integration_manifest,
    _integration_args,
    _integration_selection,
)
from agent_toolkit._testing.lane_support import _create, _create_args, _invoke, _selection


@pytest.mark.parametrize("legacy_document", [False, True])
@pytest.mark.parametrize("legacy_launch", [False, True])
def test_progress_reads_initial_assignments_without_backdating_additions(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, legacy_document: bool, legacy_launch: bool
) -> None:
    lane = "lane-01"
    first, added, transferred = [f"20261023-000001-00{number}.md" for number in (1, 2, 3)]
    start = "2026-10-23T00:01:00+00:00"
    later = "2026-10-23T00:02:00+00:00"
    selection = tmp_path / "selection.yaml"
    owner = lane_records.record_directory(str(tmp_path), "develop")
    owner.mkdir(parents=True)
    path = owner / f"{lane}.json"
    handoff = tmp_path / "handoff.md"
    handoff.write_text(f"{later} 着手待ち: {added},{transferred}\n", encoding="utf-8")
    record = {
        "lane": lane,
        "base_branch": "develop",
        "selection_file": str(selection),
        "worktree": str(tmp_path),
        "common_dir": str(tmp_path),
    }
    inputs = {
        "担当種別": "レーン担当",
        "所有登録": str(path),
        "統合先branch": "develop",
        "レーン識別子": lane,
        "選定結果の出力先ファイル": str(selection),
        "引き継ぎ記録先": str(handoff),
    }
    if legacy_launch:
        inputs["レーン開始時刻"] = start
    else:
        record["lane_started_at"] = start
    path.write_text(json.dumps(record), encoding="utf-8")
    document = {
        "選定": [
            {"WI": first, "レーン": lane},
            {"WI": added, "レーン": lane},
            {"WI": transferred, "レーン": lane, "移管元レーン": ["lane-02"]},
        ],
        "追加WI": [added],
    }
    if legacy_document:
        document["初回配分"] = {"レーン割当": {first: lane, transferred: "lane-02"}}
    else:
        document.update({"レーン順序": [lane], "レーン上限の候補数": 3})
    info = session_registry.ResumeInfo(
        engine="codex",
        cwd=str(tmp_path),
        model=None,
        effort=None,
        model_type=None,
        launch_kind="delegate",
        turn_seq=1,
        status="running",
    )
    evidence = progress_evidence._current_lane(info, inputs, tmp_path, lambda *_: document)
    assert evidence is not None and evidence.pending == {first, added, transferred}
    assert evidence.selected_by == {first: datetime.datetime.fromisoformat(start).timestamp()}
    events, selected = progress_evidence._starts(
        tmp_path, inputs, evidence.pending, float("inf"), integrated=evidence.integrated
    )
    timestamp = datetime.datetime.fromisoformat(later).timestamp()
    assert selected == {added: timestamp, transferred: timestamp}
    assert events == {added: (timestamp, False), transferred: (timestamp, False)}


def test_progress_reads_allocation_of_lane_created_without_selection(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`atk lane create --wi`のレーンは、process-loopの起動入力で登録の`wis`を割当とする。

    起動入力は選定結果の出力先ファイルを持たない。 pyfltr: allow-comment
    """
    wi = "20261207-100000-001.md"
    lane = "lane-20261207-100000-001"
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    monkeypatch.setenv(lane_records.SESSION_ENV, "orchestrator")
    code, created, stderr = _invoke(capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", lane, "--wi", wi)
    assert code == 0, stderr
    inputs = {
        "担当種別": "レーン担当",
        "所有登録": created["record_path"],
        "統合先worktree": str(repo),
        "統合先branch": "main",
        "レーン識別子": lane,
        "環境構築": "レーン担当が実行",
    }
    info = session_registry.ResumeInfo(
        engine="claude",
        cwd=created["worktree"],
        model=None,
        effort=None,
        model_type=None,
        launch_kind="delegate",
        turn_seq=1,
        status="running",
    )

    evidence = progress_evidence._current_lane(info, inputs, tmp_path, lambda *_: None)

    assert evidence is not None and evidence.pending == {wi}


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
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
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
        manager_conversation.use(monkeypatch, manager)

        async def delivered_by_separate_start() -> tuple[str, dict[str, str]]:
            started = await mcp_tools.start(str(worktree), subagent_md_path="exec", extra_params=launch_input)
            session = manager.sessions[started["session_id"]]
            assert session.start_request is not None
            delivered = task_documents.task_prompt_inputs(session.start_request.prompt)
            assert "レーン開始時刻" not in delivered
            return session.session_id, delivered

        first_session, first_inputs = await delivered_by_separate_start()
        foreign = git_repository.init_repository(tmp_path / "foreign", initial_branch="main", commit_message="別リポジトリ")
        record_path = pathlib.Path(record["record_path"])
        before_reject = record_path.read_bytes()
        with pytest.raises(ActionableError, match="Git共通ディレクトリ・統合先branchと一致しない"):
            prepare_lane_owner_inputs(role, {**launch_input, "統合先worktree": str(foreign)})
        assert record_path.read_bytes() == before_reject
        monkeypatch.setattr(lane_create, "_initial_launch_time", lambda: next_time)
        code, restarted, stderr = _invoke(capsys, *_create_args(repo, selected))
        assert code == 0 and restarted["lane_started_at"] == first_time, stderr
        assert "レーン開始時刻" not in prepare_lane_owner_inputs(role, launch_input)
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
        check_progress({**delivered, "レーン開始時刻": next_time})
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
        code, reused, stderr = _invoke(capsys, *_create_args(repo, selected))
        assert reused["lane_started_at"] == first_time
        assert "レーン開始時刻" not in prepare_lane_owner_inputs(role, launch_input)
        assert code == 0 and reused["worktree"] == record["worktree"] and reused["branch"] == record["branch"], stderr
        assert git_repository.git_output(worktree, "rev-parse", "HEAD") == advanced
        assert (worktree / "other-lane").read_text(encoding="utf-8") == "他レーンの成果"
        integration_session, integrated_inputs = await delivered_by_separate_start()
        assert integration_session not in {first_session, resumed_session}
        check_progress(integrated_inputs)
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
        code, next_run, stderr = _invoke(capsys, *_create_args(repo, another_selection))
        assert code == 0 and next_run["lane_started_at"] == next_time, stderr
        assert "レーン開始時刻" not in prepare_lane_owner_inputs(role, launch_input)
