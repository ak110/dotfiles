"""スーパーバイザーがオーケストレーターを起こす伝言に添える、担当の終了の次の操作と集約の候補。  pyfltr: allow-comment

外部（agents_server）は`supervisor_test`の偽物の操作で置き換え、レーンの所有登録と報告は隔離した領域に置く。
"""

from __future__ import annotations

import itertools
import json
import pathlib
import time
from typing import Any

import pytest

from agent_toolkit._atk import lane_records, lane_report
from agent_toolkit._atk.loop import runner, supervisor_lines
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps, _started
from agent_toolkit._common import session_registry
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_support import hold_leases

_STAMPS = itertools.count(1)


def _lane(
    tmp_path: pathlib.Path, lane: str, repo: str, branch: str, *phases: str, finalized: bool = False, merge: bool = True
) -> None:
    """所有登録と、`phases`の順に保存した報告を置く。  pyfltr: allow-comment"""
    directory = tmp_path / "lanes"
    (directory / lane_report.REPORTS).mkdir(parents=True, exist_ok=True)
    record: dict[str, Any] = {"lane": lane, "repo": repo, "branch": f"lane/{lane}", "base_branch": branch}
    if finalized:
        record["integration"] = {"phase": "finalized"}
    (directory / f"{lane}.json").write_text(json.dumps(record), encoding="utf-8")
    for phase in phases:
        report = {"lane_id": lane, "phase": phase, "head": "a" * 40, "summary": "報告", "merge": merge}
        (directory / lane_report.REPORTS / f"{lane}-{next(_STAMPS)}-{phase}.json").write_text(
            json.dumps(report), encoding="utf-8"
        )


def _integration_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith("- 集約の候補:")]


def test_lanes_waiting_on_the_same_target_ride_the_wake(tmp_path: pathlib.Path) -> None:
    ops = FakeOps(tmp_path)
    supervisor, orchestrator = _started(tmp_path, ops)
    _lane(tmp_path, "lane-a", "/repo", "develop", "plan_ready", "integration_ready")
    _lane(tmp_path, "lane-n", "/repo", "develop", "integration_ready", merge=False)
    _lane(tmp_path, "lane-x", "/other", "develop", "integration_ready")
    _lane(tmp_path, "lane-y", "/repo", "release", "integration_ready")
    _lane(tmp_path, "lane-p", "/repo", "develop", "plan_ready")
    _lane(tmp_path, "lane-d", "/repo", "develop", "integration_ready", "integrated", finalized=True)
    _lane(tmp_path, "lane-f", "/repo", "develop", "integration_ready", finalized=True)
    ops.status[orchestrator] = "completed"
    ops.end("worker-a")
    supervisor.step(NOW + 10, "gen-1")
    assert not _integration_lines(ops.sent[0][1]), "取り込み先ごとに1本だけなら載せない"

    _lane(tmp_path, "lane-b", "/repo", "develop", "blocked", "integration_ready")
    ops.status[orchestrator] = "completed"
    ops.end("worker-b")
    supervisor.step(NOW + 20, "gen-1")
    lines = _integration_lines(ops.sent[1][1])
    assert len(lines) == 1
    assert "/repo（develop）" in lines[0]
    assert "lane-a、lane-b" in lines[0], "統合準備を報告した順に並べる"
    for other in ("lane-n", "lane-x", "lane-y", "lane-p", "lane-d", "lane-f"):
        assert other not in lines[0]


def test_lanes_waiting_on_the_same_target_alone_do_not_wake(tmp_path: pathlib.Path) -> None:
    ops = FakeOps(tmp_path)
    supervisor, orchestrator = _started(tmp_path, ops)
    _lane(tmp_path, "lane-a", "/repo", "develop", "integration_ready")
    _lane(tmp_path, "lane-b", "/repo", "develop", "integration_ready")
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    assert not ops.sent, "集約の候補だけではオーケストレーターを起こさない"


def test_the_next_action_of_a_worker_end_reaches_the_orchestrator(tmp_path: pathlib.Path) -> None:
    ops = FakeOps(tmp_path)
    supervisor, orchestrator = _started(tmp_path, ops)
    action = "後任を起動する: atk agents start --handoff-from worker-a\n応答待ち（返却から 5 秒）"
    ops.end("worker-a", status="failed", next_action=action)
    ops.end("worker-b")
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    text = ops.sent[0][1]
    item = text[text.index("worker-a") : text.index("worker-b")]
    assert "後任を起動する: atk agents start --handoff-from worker-a" in item
    assert "応答待ち（返却から 5 秒）" in item
    assert "次の操作" not in text[text.index("worker-b") :], "案内の無い終了には付けない"


def test_integration_groups_join_placements_and_keep_only_included_lanes(tmp_path: pathlib.Path) -> None:
    """登録はリポジトリ・統合先ごとの置き場所と旧い会話の置き場所に分かれうるので、置き場所をまたいで組を作る。

    持ち主を限定する`include`が偽を返したレーンは数えない。  pyfltr: allow-comment
    """
    _lane(tmp_path / "placement", "lane-a", "/repo", "develop", "integration_ready")
    _lane(tmp_path / "legacy", "lane-b", "/repo", "develop", "integration_ready")
    _lane(tmp_path / "legacy", "lane-z", "/repo", "develop", "integration_ready")
    directories = (tmp_path / "placement" / "lanes", tmp_path / "legacy" / "lanes")
    assert lane_report.integration_groups(*directories) == [("/repo", "develop", ["lane-a", "lane-b", "lane-z"])]
    assert lane_report.integration_groups(*directories, include=lambda record, _report: record["lane"] != "lane-z") == [
        ("/repo", "develop", ["lane-a", "lane-b"])
    ]
    assert not lane_report.integration_groups(*directories, include=lambda record, _report: record["lane"] == "lane-a")
    (directories[1] / "lane-a.json").write_bytes((directories[0] / "lane-a.json").read_bytes())
    assert lane_report.integration_groups(*directories) == [("/repo", "develop", ["lane-a", "lane-b", "lane-z"])], (
        "両方の置き場所に登録が残るレーンは1回だけ数える"
    )


@pytest.mark.parametrize(
    ("cutoff_hour", "slot_hour"),
    [(2, 3), (7, 8), (11, 12), (16, 17), (21, 22)],
)
def test_each_release_cutoff_wakes_the_orchestrator_just_after_it_passes(
    tmp_path: pathlib.Path, cutoff_hour: int, slot_hour: int
) -> None:
    """スーパーバイザーは締切の直前に起こさず、締切の直後に便の締切を送る。  pyfltr: allow-comment"""
    cutoff = time.mktime((2026, 12, 9, cutoff_hour, 0, 0, 0, 0, -1))
    ops = FakeOps(tmp_path)
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    supervisor.step(cutoff - 60, "gen-1")
    orchestrator = supervisor.state.orchestrator
    assert orchestrator is not None
    ops.status[orchestrator] = "completed"

    supervisor.step(cutoff - 1, "gen-1")
    assert not ops.sent, "締切の前は便の締切で起こさない"

    supervisor.step(cutoff + 1, "gen-1")
    slot = time.mktime((2026, 12, 9, slot_hour, 0, 0, 0, 0, -1))
    assert len(ops.sent) == 1
    expected = f"リリースの便（{supervisor_lines.clock(slot)}）の締切（{supervisor_lines.clock(cutoff)}）を過ぎた"
    assert expected in ops.sent[0][1]


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("current", True),
        ("old-only", False),
        ("old-reposted", False),
        ("already-integrated", False),
        ("foreign", False),
        ("missing-sender", False),
        ("foreign-lease", False),
        ("other-target", False),
        ("no-merge", False),
    ],
)
def test_reintegration_group_requires_fresh_report_and_supervisor_ownership(tmp_path, monkeypatch, case, expected):
    ops = FakeOps(tmp_path)
    supervisor, orchestrator = _started(tmp_path, ops)
    live = runner.AgentsOperations(tmp_path / "supervisor")
    live.supervisor_id = supervisor.supervisor_id
    monkeypatch.setattr(live, "journal", ops.journal)
    monkeypatch.setattr(ops, "integration_queue", live.integration_queue)
    root = tmp_path / "placements"
    placed = root / "first"
    monkeypatch.setattr(lane_records, "lanes_root", lambda: root)
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="develop", commit_message="既存の統合")
    old = git_repository.git_output(repo, "rev-parse", "HEAD")
    git_repository.run_git(repo, "switch", "-c", "lane/lane-ci")
    revised = git_repository.commit_all(repo, "fix: CIの是正")
    git_repository.run_git(repo, "switch", "develop")
    if case == "already-integrated":
        git_repository.run_git(repo, "merge", "--ff-only", revised)
    status = git_repository.git_output(repo, "rev-parse", "HEAD")

    first_wi = "20261201-000000-001.md"
    first = placed / "lane-first.json"
    first_record = {
        "lane": "lane-first",
        "repo": str(repo),
        "branch": "lane/lane-first",
        "base_branch": "master" if case == "other-target" else "develop",
        "wis": [first_wi],
    }
    placed.mkdir(parents=True)
    first.write_text(json.dumps(first_record), encoding="utf-8")
    lane_report.save(
        first, lane_report.LaneReport(lane_id="lane-first", phase="integration_ready", head=old, merge=True, summary="先行候補")
    )
    record_path = placed / "lane-ci.json"
    ci_wi = "20261201-000000-002.md"
    record = {
        "lane": "lane-ci",
        "repo": str(repo),
        "branch": "lane/lane-ci",
        "base_branch": "develop",
        "wis": [ci_wi],
        "processed_wis": [ci_wi],
        "integration": {
            "phase": "finalized",
            "old_head": old,
            "new_head": status,
            "integrated_head": status,
        },
    }
    record_path.write_text(json.dumps(record), encoding="utf-8")
    held: dict[str, str | None] = {first_wi: supervisor.supervisor_id}
    if case == "foreign-lease":
        held[ci_wi] = "some-other-owner"
    hold_leases(monkeypatch, held)
    lane_report.save(
        record_path,
        lane_report.LaneReport(
            lane_id="lane-ci",
            phase="integration_ready",
            head=old,
            merge=True,
            summary="旧候補",
        ),
    )
    lane_report.save(
        record_path,
        lane_report.LaneReport(
            lane_id="lane-ci",
            phase="integrated",
            head=old,
            integrated_head=old,
            summary="旧回は最終化済み",
        ),
    )
    if case != "old-only":
        head = old if case == "old-reposted" else revised
        ready = lane_report.LaneReport(
            lane_id="lane-ci",
            phase="integration_ready",
            head=head,
            merge=case != "no-merge",
            summary="次の候補",
        )
        path = lane_report.save(record_path, ready)
        directory = session_registry.registry_directory()
        directory.mkdir(parents=True, exist_ok=True)
        if case != "missing-sender":
            record_json = {
                "owner_root_session_id": "other-supervisor" if case == "foreign" else supervisor.supervisor_id,
                "task_role": "exec.subagent.md",
                "prompt": "次の文書の手順を実行せよ。\n入力:\nレーン識別子: lane-ci\n",
            }
            (directory / "worker.json").write_text(json.dumps(record_json), encoding="utf-8")
        ops.notice("worker", text=lane_report.report_notice_body(ready, path))
        ops.end("worker", text=f"統合準備完了\n報告: {path}\n")
    else:
        ops.end("normal-worker")
    ops.status[orchestrator] = "completed"
    original = record_path.read_bytes()
    supervisor.step(NOW + 15, "gen-1")
    lines = _integration_lines(ops.sent[0][1])
    assert bool(lines) is expected
    if expected:
        assert len(lines) == 1 and "lane-first、lane-ci" in lines[0]
    assert record_path.read_bytes() == original
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == status
