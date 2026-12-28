from __future__ import annotations

import datetime
import json
import os
import pathlib
import shlex
import sys
import time
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import (
    lane_cleanup,
    lane_merge_queue,
    lane_records,
    lane_result,
    status_resources,
    worktree_usage,
)
from agent_toolkit._atk.loop import retired_lane_metrics, runner, snapshot
from agent_toolkit._atk.wi import entries, frontmatter, merge_verification, sync
from agent_toolkit._common import atomic_file, session_launchers, state_paths
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_integration_support import _finalize_lane_for_cleanup
from agent_toolkit._testing.lane_support import _invoke
from agent_toolkit._testing.process_flow_support import _add_awi, _create_lane, _Flow, _implement
from agent_toolkit._testing.process_flow_support import _flow as _flow
from agent_toolkit._testing.process_loop_snapshot_support import git, write_wi

_WI = "20261207-100000-001.md"
_OTHER_LANE = "lane-02"
pytestmark = pytest.mark.usefixtures("own_process_tree", "leaf_git_commands")


def _reports(
    record: dict[str, Any], path: pathlib.Path, supervisor: pathlib.Path, now: int, head: str, plan: pathlib.Path
) -> list[pathlib.Path]:
    lane_id = record["lane"]
    directory = lane_result.reports_directory(path)
    directory.mkdir(exist_ok=True)
    # 準備の取り込みが今の時刻で書いた記録は、時刻を決めた記録より後になるため除く。 pyfltr: allow-comment(判断の理由)
    for written in directory.glob("*.json"):
        written.unlink()
    result = []
    for offset, phase, fields in [
        (1000, "plan_ready", {"plan_files": [str(plan)], "merge": True}),
        (500, "integration_ready", {"review": {"verdict": "pass", "record": "/reviews/verified.md", "head": head}}),
        (100, "integrated", {"integrated_head": record["integration"]["integrated_head"]}),
    ]:
        report = directory / f"{lane_id}-{(now - offset) * 1_000_000_000}-{phase}.json"
        report.write_text(
            json.dumps({"lane_id": lane_id, "phase": phase, "head": head, "summary": "試験", **fields}), encoding="utf-8"
        )
        (supervisor / "events" / f"{offset}.md").write_text(f"報告: {report}\n", encoding="utf-8")
        result.append(report)
    return result


def _accept_same_second_report(
    monkeypatch: pytest.MonkeyPatch,
    record: pathlib.Path,
    example: pathlib.Path,
    now: int,
) -> pathlib.Path:
    with monkeypatch.context() as patch:
        patch.setattr(lane_result.time, "time_ns", lambda: (now - 100) * 1_000_000_000 + 500_000_000)
        return lane_result.save(record, lane_result.read_report(example).model_copy(update={"treatments": ("同じ秒の記録",)}))


def _verification(record: dict[str, Any], now: int) -> pathlib.Path:
    root = lane_records.integration_directory(record)
    for seq, code in enumerate((1, 0), start=1):
        path = root / "verification-0-test" / str(seq) / "record.json"
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(json.dumps({"child_exit_code": code, "timed_out": False}), encoding="utf-8")
        os.utime(path, (now - 800 + seq, now - 800 + seq))
    return root


def _review(state_root: pathlib.Path, lane_id: str, head: str, plan: pathlib.Path) -> None:
    directory = session_launchers.registry_directory(state_root)
    directory.mkdir(parents=True, exist_ok=True)

    def released(session: str, info: dict[str, object]) -> None:
        payload = {
            "version": 3,
            "session_id": session,
            "updated_at": "2026-12-18T00:00:00+00:00",
            "released_reason": "retention_expired",
            "handoff_info": info,
        }
        (directory / f"{session}.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    released("lane-worker", {"task_role": "exec.subagent.md", "prompt": f"入力:\nレーン識別子: {lane_id}\n"})
    body = f"状態: completed\nレビューHEAD: {head}\n未解決の指摘数: 0\nレビュー開始時点: {head}\n再レビュー: 不要（合格）"
    released(
        "review-worker",
        {
            session_launchers.LAUNCHER_KEY: "lane-worker",
            "prompt": f"入力:\n計画: {plan}\n対象HEAD: {head}\nround: 1",
            "task_role": "exec-review.subagent.md",
            "status": "completed",
            "turn_seq": 2,
            "followup_prompts": [f"再レビューせよ\nround: 2\n対象HEAD: {head}"],
            "final_responses": [[1, body], [2, body]],
        },
    )


def _snapshot(capsys: pytest.CaptureFixture[str], *, as_json: bool) -> str:
    with pytest.raises(SystemExit) as ended:
        atk.main(["wi", "process-loop", "snapshot", *(["--json"] if as_json else [])])
    assert ended.value.code == 0
    return capsys.readouterr().out


@pytest.mark.parametrize(
    "route",
    [
        "normal",
        "shared",
        "corrupt",
        "mismatched",
        "save-error",
        "wrong-round",
        "wrong-head",
        "same-second",
        "same-second-ambiguous",
        "same-head-overlap",
        "retry-after-reports-moved",
        "force-after-reports-moved",
        "publish-error",
    ],
)
@pytest.mark.cpu_limit(4.0, reason="実Gitの作成・取り込み・回収と、回収後に集計を読むCLIを通す。")
def test_retired_lane_metrics_through_cleanup_and_cli(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], route: str
) -> None:
    now = int(time.time())
    state = tmp_path / "state"
    supervisor = state / "process-loop" / "supervisor"
    (supervisor / "events").mkdir(parents=True)
    (supervisor / "state.json").write_text('{"supervisor_id": "sup-session-1"}', encoding="utf-8")
    monkeypatch.setattr(state_paths, "state_dir", lambda: state)
    notes = tmp_path / "notes"
    notes.mkdir()
    git(notes, "init", "-b", "main")
    for name, status in [(_WI, "adopted"), ("20261207-100200-001.md", "inbox")]:
        write_wi(
            notes / "2026" / "12" / name,
            frontmatter=f"target_repo: github.com/ak110/dotfiles\ntype: awi\nstate: {status}",
            body="# 集計の試験",
        )
    git(notes, "add", ".")
    git(
        notes,
        "commit",
        "-m",
        "検証対象の古い積み残しを記録",
        env={"GIT_AUTHOR_DATE": f"@{now - 14_400}", "GIT_COMMITTER_DATE": f"@{now - 14_400}"},
    )
    monkeypatch.setattr(runner, "root", lambda: supervisor)
    monkeypatch.setattr(snapshot.wi_private_notes, "default_private_notes", lambda _home=None: notes)
    monkeypatch.setattr(status_resources, "queue_pressure", lambda _now: None)
    monkeypatch.setattr(status_resources, "load_pressure", lambda: None)
    monkeypatch.setattr(worktree_usage, "process_activity", lambda *_args: None)
    _repo, result, worktree, head = _finalize_lane_for_cleanup(
        tmp_path, monkeypatch, capsys, feature_name="feature.txt", feature_text="取り込み済み成果"
    )
    path = pathlib.Path(result["record_path"])
    record = json.loads(path.read_text(encoding="utf-8"))
    lane_id = record["lane"]
    record.update(
        wis=[_WI],
        processed_wis=[_WI],
        lane_started_at=datetime.datetime.fromtimestamp(now - 1200, tz=datetime.UTC).isoformat(),
    )
    completed_at = now - {"wrong-round": 75, "same-second": 100, "same-second-ambiguous": 100}.get(route, 101)
    record["integration"]["finalization_values"]["completed_at"] = datetime.datetime.fromtimestamp(
        completed_at, tz=datetime.UTC
    ).isoformat()
    if route == "same-head-overlap":
        record["previous_integration"] = {
            "phase": "finalized",
            "new_head": record["integration"]["new_head"],
            "integrated_head": record["integration"]["integrated_head"],
        }
    lane_records.save(path, record)
    plan = tmp_path / "plan.md"
    reports = _reports(record, path, supervisor, now, head, plan)
    if route in {"same-second", "same-second-ambiguous"}:
        accepted = _accept_same_second_report(monkeypatch, path, reports[-1], now)
        if route == "same-second":
            reports.pop().unlink()
            (supervisor / "events" / "100.md").unlink()
        reports.append(accepted)
        (supervisor / "events" / "authenticated.md").write_text(f"報告: {accepted}\n", encoding="utf-8")
    if route == "wrong-head":
        older = json.loads(reports[-1].read_text(encoding="utf-8"))
        older["integrated_head"] = "a" * 40
        reports[-1].write_text(json.dumps(older), encoding="utf-8")
    evidence = _verification(record, now)
    summary_dir = state / "retired-lane-metrics"
    _review(state, lane_id, head, plan)
    current = path.with_name(f"{_OTHER_LANE}.json")
    real_write = atomic_file.atomic_write
    real_retire = lane_records.retire_record
    real_publish = retired_lane_metrics._publish

    def fail_retire(_path: pathlib.Path, _lock: lane_records.LaneLock, *, receipt: pathlib.Path | None = None) -> None:
        assert receipt is not None and not receipt.exists()
        assert not evidence.is_dir() and not any(report.exists() for report in reports)
        raise OSError("報告を移した直後の合成中断")

    def fail_publish(_key: str) -> None:
        raise OSError("登録を外した直後の合成中断")

    if route == "shared":
        git_repository.run_git(worktree, "switch", "-c", "live-shared")
        lane_records.save(
            current, {**record, "lane": _OTHER_LANE, "branch": "live-shared", "integration": None, "processed_wis": []}
        )
        (worktree / "dirty.txt").write_text("現行担当の成果", encoding="utf-8")
    elif route == "corrupt":
        path.write_text("{", encoding="utf-8")
    elif route == "mismatched":
        lane_records.save(path, {**record, "lane": _OTHER_LANE})
    elif route == "save-error":

        def fail_summary(target: pathlib.Path, content: str, **kwargs: Any) -> None:
            if target.parent == summary_dir:
                raise OSError("合成試験: 集計の書き込み失敗")
            real_write(target, content, **kwargs)

        monkeypatch.setattr(atomic_file, "atomic_write", fail_summary)
    elif route in {"retry-after-reports-moved", "force-after-reports-moved"}:
        monkeypatch.setattr(lane_records, "retire_record", fail_retire)
    elif route == "publish-error":
        monkeypatch.setattr(retired_lane_metrics, "_publish", fail_publish)

    force = ("--force", "--reason", "無効な登録を解放する試験")
    extra = {"shared": ("--discard",), "corrupt": force, "mismatched": force}.get(route, ())
    code, cleanup, stderr = _invoke(capsys, "delete", "--record", str(path), *extra)
    if route == "save-error":
        assert code == 1 and not cleanup["removed"] and path.exists(), stderr
        assert "集計の書き込み失敗" in cleanup["retained"][0]["reason"]
        assert evidence.is_dir() and all(report.is_file() for report in reports)
        monkeypatch.setattr(atomic_file, "atomic_write", real_write)
        code, cleanup, stderr = _invoke(capsys, "delete", "--record", str(path))
    if route in {"retry-after-reports-moved", "force-after-reports-moved"}:
        assert code == 1 and not cleanup["removed"] and path.exists(), stderr
        assert len(list(summary_dir.glob("pending-*.json"))) == 1
        assert not list(summary_dir.glob("receipt-*.json"))
        monkeypatch.setattr(lane_records, "retire_record", real_retire)
        if route == "force-after-reports-moved":
            path.write_text("破損登録", encoding="utf-8")
        code, cleanup, stderr = _invoke(
            capsys, "delete", "--record", str(path), *(force if route == "force-after-reports-moved" else ())
        )
    assert code == 0 and cleanup["removed"] == [lane_id] and not path.exists(), (cleanup, stderr)
    if route == "shared":
        assert cleanup["detached"] == [{"lane": lane_id, "shared_with": [str(current)]}]
        assert (worktree / "dirty.txt").read_text(encoding="utf-8") == "現行担当の成果"
        assert git_repository.git_output(worktree, "branch", "--show-current").strip() == "live-shared"
    if route in {"normal", "save-error"}:
        assert not evidence.exists() and not any(report.exists() for report in reports)
    if route in {
        "corrupt",
        "mismatched",
        "wrong-round",
        "wrong-head",
        "same-second-ambiguous",
        "same-head-overlap",
        "force-after-reports-moved",
    }:
        assert not list(summary_dir.glob("[0-9a-f]*.json"))
        assert not list(summary_dir.glob("receipt-*.json"))
        assert "起動から取り込みまで 未記録" in _snapshot(capsys, as_json=False)
        return
    if route == "publish-error":
        assert cleanup["metrics_issues"] == [{"lane": lane_id, "reason": "登録を外した直後の合成中断"}]
        assert len(list(summary_dir.glob("receipt-*.json"))) == 1
        assert not list(summary_dir.glob("[0-9a-f]*.json"))
    else:
        assert len(list(summary_dir.glob("[0-9a-f]*.json"))) == 1
    rows = json.loads(_snapshot(capsys, as_json=True))["recent_integrated_lanes"]
    (entry,) = [row for row in rows if row["lane"] == lane_id]
    assert entry["registration"] == "retired" and entry["wi_count"] == 1
    timeline = entry["timeline"]
    expected_integration = now - 99.5 if route == "same-second" else now - 100
    assert timeline["stages"][0]["at"] == now - 1200 and timeline["integrated_at"] == expected_integration
    assert timeline["verification_runs"] == 2 and timeline["verification_failures"] == [now - 799]
    assert timeline["review_count"] == 2
    text = _snapshot(capsys, as_json=False)
    assert "起動から取り込みまで 18分20秒" in text
    for expected in ("統合時の検証 2回・失敗 1回", "実行レビュー 2回", "段階: 起動 "):
        assert expected in text
    assert "起動 未記録" not in text
    if route == "publish-error":
        monkeypatch.setattr(retired_lane_metrics, "_publish", real_publish)
        lane_cleanup.cleanup(frozenset())
        assert not list(summary_dir.glob("receipt-*.json"))
        assert len(list(summary_dir.glob("[0-9a-f]*.json"))) == 1


def _notify_supervisor(flow: _Flow, report: str) -> None:
    events = runner.root() / "events"
    events.mkdir(parents=True, exist_ok=True)
    (runner.root() / "state.json").write_text('{"supervisor_id": "sup-session-1"}', encoding="utf-8")
    (events / f"{len(list(events.iterdir()))}.md").write_text(f"報告: {report}\n", encoding="utf-8")


def _started_earlier(record: dict[str, Any], seconds: int) -> float:
    path = pathlib.Path(record["record_path"])
    started = time.time() - seconds
    saved = json.loads(path.read_text(encoding="utf-8"))
    saved["lane_started_at"] = datetime.datetime.fromtimestamp(started, tz=datetime.UTC).isoformat()
    path.write_text(json.dumps(saved), encoding="utf-8")
    return started


def _deliver(flow: _Flow, phase: str, head: str) -> dict[str, Any]:
    options = {"integrated": ["--run-verification", f"{shlex.quote(sys.executable)} -c pass"], "submitted": ["--push"]}[phase]
    result = json.loads(flow.ok("lane", "submit", "--lane", "lane-01", "--reviewed-head", head, *options))
    assert result["phase"] == phase
    _notify_supervisor(flow, result["report"])
    return result


def _enter_target(flow: _Flow, wi: str) -> float:
    path = entries.entry_path(flow.notes, wi)
    data, body = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8")) or ({}, "")
    entered = datetime.datetime.now(datetime.UTC)
    data |= {"state": "adopted", "adopted_at": entered.isoformat()}
    path.write_text(frontmatter.serialize_frontmatter(data, body), encoding="utf-8")
    git_repository.commit_all(flow.notes, "test: 採用")
    return entered.timestamp()


def _retired_rows(flow: _Flow) -> list[dict[str, Any]]:
    # 表示は秒の単位の現在時刻より後の記録を数えない。 pyfltr: allow-comment(判断の理由)
    with pytest.MonkeyPatch.context() as patch:
        later = time.time() + 1
        patch.setattr(time, "time", lambda: later)
        rows = json.loads(flow.ok("wi", "process-loop", "snapshot", "--json"))["recent_integrated_lanes"]
    return [row for row in rows if row["lane"] == "lane-01"]


@pytest.mark.parametrize(
    ("phase", "remade_before_entering"),
    [*((phase, False) for phase in sorted(retired_lane_metrics.DELIVERED_PHASES)), ("submitted", True)],
)
@pytest.mark.cpu_limit(8.0, reason="実Gitで、作成・受け渡し・回収・作り直しを通し、回収後の表示をCLIで読む。")
def test_every_way_of_delivering_a_lane_keeps_its_values_after_cleanup(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, phase: str, remade_before_entering: bool
) -> None:
    monkeypatch.setattr(status_resources, "queue_pressure", lambda _now: None)
    monkeypatch.setattr(status_resources, "load_pressure", lambda: None)
    monkeypatch.setattr(worktree_usage, "process_activity", lambda *_args: None)
    monkeypatch.setattr(merge_verification, "check", lambda _text, *, head: merge_verification.Verification(f"CI成功: {head}"))
    bare = git_repository.init_bare_repository(flow.tmp / "lane-origin.git")
    git = lane_records.git
    monkeypatch.setattr(
        lane_records, "git", lambda repo, *argv: git(repo, *(str(bare) if value == "origin" else value for value in argv))
    )
    git(flow.repo, "push", "--quiet", str(bare), "HEAD:refs/heads/main")
    first, second, third = (_add_awi(flow, title) for title in ("first", "second", "third"))

    record = _create_lane(flow, "lane-01", first)
    started = _started_earlier(record, 1200)
    result = _deliver(flow, phase, _implement(flow, record, first))
    if phase == "submitted":
        returned = f"{{body}}\n続きのブランチ: `{result['branch']}`\n"
        with sync.local_save(False):
            lane_merge_queue._edit(
                [first], "test: 戻す", lambda data, body: (data, returned.format(body=body)), branch=result["branch"]
            )
        flow.ok("wi", "start-processing", first, "--target-repo", str(flow.repo))
        (pathlib.Path(record["worktree"]) / "src" / "first.py").write_text("VALUE = 2\n", encoding="utf-8")
        _deliver(flow, phase, git_repository.commit_all(pathlib.Path(record["worktree"]), f"fix: first\n\nWI: {first}"))
    assert json.loads(flow.ok("lane", "delete", "--record", record["record_path"]))["removed"] == ["lane-01"]
    if phase == "integrated":
        (row,) = _retired_rows(flow)
        assert row["registration"] == "retired" and row["wi_count"] == 1
        assert row["timeline"]["stages"][0]["at"] == pytest.approx(started, abs=1.0)
        assert row["timeline"]["verification_runs"] == 1
        return

    entered = None if remade_before_entering else _enter_target(flow, first)
    again = _create_lane(flow, "lane-01", second, third)
    restarted = _started_earlier(again, 0)
    for wi in (second, third):
        head = _implement(flow, again, wi)
    _deliver(flow, phase, head)
    assert json.loads(flow.ok("lane", "delete", "--record", again["record_path"]))["removed"] == ["lane-01"]
    entered = entered or _enter_target(flow, first)
    (row,) = _retired_rows(flow)
    assert row["registration"] == "retired" and row["wi_count"] == 1, "まだ入っていない作り直しの値を混ぜない"
    assert row["timeline"]["stages"][0]["at"] == pytest.approx(started, abs=1.0)
    assert [stage["phase"] for stage in row["timeline"]["stages"]] == ["started", "submitted", "submitted"]
    assert row["timeline"]["integrated_at"] == pytest.approx(entered, abs=1.0)
    entered = max(_enter_target(flow, wi) for wi in (second, third))
    (row,) = _retired_rows(flow)
    assert row["wi_count"] == 2 and row["timeline"]["integrated_at"] == pytest.approx(entered, abs=1.0)
    assert row["timeline"]["stages"][0]["at"] == pytest.approx(restarted, abs=1.0)
    assert [stage["phase"] for stage in row["timeline"]["stages"]] == ["started", "submitted"]


def test_summary_follows_the_exact_report_and_is_pruned_at_24_hours(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    monkeypatch.setattr(state_paths, "state_dir", lambda: state)
    now = int(time.time())
    integrated = now - 100
    report = tmp_path / "first" / "reports" / "lane-09-integration.json"
    unrelated = tmp_path / "second" / "reports" / report.name
    owned = (integrated, "integrated", report)
    other = (integrated + 1, "integrated", unrelated)
    summary = retired_lane_metrics.Metrics(now, now - 1200, 3, 0, [], None)
    registration = tmp_path / "registration.json"
    record = {
        "lane_started_at": now - 1200,
        "integration": {
            "phase": "finalized",
            "new_head": "a" * 40,
            "integrated_head": "b" * 40,
            "finalization_values": {"completed_at": integrated - 1},
        },
    }
    registration.write_text(json.dumps(record), encoding="utf-8")
    identity = retired_lane_metrics._integration(record)
    assert identity is not None
    key = state / "retired-lane-metrics" / retired_lane_metrics._key(report)
    evidence = retired_lane_metrics.Capture(identity.generation, key.name, integrated, summary)
    receipt = retired_lane_metrics.stage(registration, evidence)
    assert receipt is not None and retired_lane_metrics.read([owned], now) is None
    registration.replace(receipt)
    retired_lane_metrics.complete(registration, evidence)
    stored = retired_lane_metrics.read([owned], now)
    assert stored == (summary, report), "同じ取り込み報告での再試行は初回の証拠を保持する"
    assert retired_lane_metrics.read([owned, other], now) is None, "別リポジトリの新しい同名レーンへ転用しない"
    assert retired_lane_metrics.read([owned, (integrated, "integrated", unrelated)], now) is None, "曖昧な報告は保留する"

    os.utime(key, (now, now))
    before_deadline = now + retired_lane_metrics.RETENTION_SECONDS - 1
    deadline = before_deadline + 1
    assert retired_lane_metrics.read([owned], before_deadline) == stored
    assert retired_lane_metrics.read([owned], deadline) is None
    unrelated_file = key.with_name("keep.json")
    unrelated_file.write_text("別用途", encoding="utf-8")
    os.utime(unrelated_file, (now, now))
    monkeypatch.setattr(lane_cleanup.time, "time", lambda: deadline)
    lane_cleanup.cleanup(frozenset())
    assert not key.exists() and unrelated_file.read_text(encoding="utf-8") == "別用途"
