"""`snapshot`のレーンの工程と、キューの再判定の伝言へ添える未割当の仕事の試験。  pyfltr: allow-comment"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib

import pytest

from agent_toolkit import atk as atk_cli
from agent_toolkit._atk import lane_records, status_resources
from agent_toolkit._atk.loop import cli as loop_cli
from agent_toolkit._atk.loop import judgment as loop_judgment
from agent_toolkit._atk.loop import periodic, snapshot
from agent_toolkit._atk.wi import assignments
from agent_toolkit._common import private_notes
from agent_toolkit._testing.process_loop_snapshot_support import init_notes, setup_supervisor_and_lanes, write_wi


def _case(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> tuple[pathlib.Path, pathlib.Path, int]:
    now = 1_796_640_000
    notes = init_notes(tmp_path, now)
    sup_dir = setup_supervisor_and_lanes(tmp_path, now, monkeypatch)
    monkeypatch.setattr(status_resources, "queue_pressure", lambda _now: None)
    monkeypatch.setattr(status_resources, "load_pressure", lambda: None)
    return notes, sup_dir, now


def _queue_lines(directory: pathlib.Path, notes: pathlib.Path, now: float) -> list[str]:
    entries = snapshot.scan_entries(notes)
    queue = snapshot.scan_queue(notes, now, entries)
    assert entries is not None and queue is not None and queue["unassigned"] is not None
    return snapshot.queue_lines(directory, queue, entries)


@pytest.mark.parametrize("old_report", [False, True])
def test_unleased_worker_remains_visible_after_a_partial_integration(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], old_report: bool
) -> None:
    notes, directory, now = _case(tmp_path, monkeypatch)
    lanes = lane_records.record_directory("/tmp/dotfiles/.git", "develop")
    sessions = tmp_path / "state" / "agents-server" / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    template = json.loads((lanes / "lane-01.json").read_text(encoding="utf-8"))
    for name, supervisor, unfinished, completed, foreign in [
        ("lane-reused", "sup-session-1", True, True, False),
        ("lane-first", "sup-session-1", True, False, False),
        ("lane-foreign-worker", "another-supervisor", True, False, False),
        ("lane-foreign-lease", "sup-session-1", True, True, True),
        ("lane-unassigned", "", True, False, False),
        ("lane-finished", "sup-session-1", False, True, False),
    ]:
        pending = "20261207-100400-001.md" if foreign else "20261207-100700-001.md"
        record = {
            **template,
            "lane": name,
            "selection": {"lane_wis": [pending], "processed_wis": [] if unfinished else [pending]},
        }
        if completed:
            record["integration"] = {
                "phase": "finalized",
                "finalization_values": {"completed_at": now - (600 if unfinished else 1200)},
            }
        (lanes / f"{name}.json").write_text(json.dumps(record), encoding="utf-8")
        if not supervisor:
            continue
        worker = {
            "owner_root_session_id": supervisor,
            "task_role": "exec.subagent.md",
            "prompt": f"次の文書の手順を実行せよ。\n入力:\nレーン識別子: {name}\n",
            "status": "completed" if name == "lane-first" else "running",
        }
        (sessions / f"worker-{name}.json").write_text(json.dumps(worker, ensure_ascii=False), encoding="utf-8")

    if old_report:
        old_time = (now - 4 * 3600) * 1_000_000_000
        for name in ("lane-reused", "lane-finished"):
            (lanes / "reports" / f"{name}-{old_time}-integrated.json").write_text("{}", encoding="utf-8")

    collect = snapshot.collect
    monkeypatch.setattr(snapshot, "collect", lambda: collect(directory, notes, now=now))
    with pytest.raises(SystemExit) as json_exit:
        atk_cli.main(["wi", "process-loop", "snapshot", "--json"])
    assert json_exit.value.code == 0
    data = json.loads(capsys.readouterr().out)
    assert {row["lane"] for row in data["lanes"]} == {"lane-01", "lane-reused", "lane-first"}
    recent = [row["lane"] for row in data["recent_integrated_lanes"]]
    assert (
        recent.count("lane-reused") == 1
        and "lane-finished" in recent
        and "lane-first" not in recent
        and "lane-foreign-lease" not in recent
    )
    assert next(row["timeline"]["integrated_at"] for row in data["lanes"] if row["lane"] == "lane-reused") == now - 600
    with pytest.raises(SystemExit) as text_exit:
        atk_cli.main(["wi", "process-loop", "snapshot"])
    assert text_exit.value.code == 0
    assert capsys.readouterr().out.count("- lane-reused [") == 2


def _attached_timeline(data: snapshot.Snapshot, lane_name: str) -> list[str]:
    assert data["recent_integrated_lanes"] is not None
    lane = next(lane for lane in data["recent_integrated_lanes"] if lane["lane"] == lane_name)
    expected = snapshot._timeline_lines(lane["timeline"])  # noqa: SLF001
    text = snapshot.format_text(data)
    assert all(line in text.splitlines() for line in expected), "同じ入力のsnapshotと同じ工程の行を示す"
    return [f"  {line}" for line in expected]


def test_snapshot_includes_recent_partial_integration_and_its_verification(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes, sup_dir, now = _case(tmp_path, monkeypatch)
    lanes_dir = lane_records.record_directory("/tmp/dotfiles/.git", "develop")
    record = {
        "lane": "lane-05",
        "repo": "/tmp/dotfiles",
        "branch": "process-wi-lane-05",
        "base_branch": "develop",
        "selection": {
            "lane_wis": ["20261207-100500-001.md", "20261207-100600-001.md"],
            "processed_wis": ["20261207-100500-001.md"],
        },
        "lane_started_at": datetime.datetime.fromtimestamp(now - 16_140, tz=datetime.UTC).isoformat(),
        "ready": True,
        "integration": {"phase": "finalized"},
        "record_path": str(lanes_dir / "lane-05.json"),
    }
    (lanes_dir / "lane-05.json").write_text(json.dumps(record), encoding="utf-8")
    for offset, phase in (
        (15_700, "plan_ready"),
        (12_000, "integration_ready"),
        (9_300, "integrated"),
        (900, "integration_ready"),
    ):
        (lanes_dir / "reports" / f"lane-05-{(now - offset) * 1_000_000_000}-{phase}.json").write_text("{}", encoding="utf-8")
    for run, offset, code in (("atk-command-1", 10_000, 1), ("atk-command-2", 9_400, 0)):
        path = lane_records.integration_directory(record) / "verification-0-aaaa" / run / "record.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"child_exit_code": code, "timed_out": False}), encoding="utf-8")
        os.utime(path, (now - offset, now - offset))

    data = snapshot.collect(sup_dir, notes, now=now)
    assert data["lanes"] is not None and data["recent_integrated_lanes"] is not None
    assert [row["lane"] for row in data["recent_integrated_lanes"]] == ["lane-05"]
    active = next(row for row in data["lanes"] if row["lane"] == "lane-05")["timeline"]
    (latest,) = data["recent_integrated_lanes"]
    assert active["ready_to_integrated_running"] is True and active["ready_to_integrated_seconds"] == 900
    assert latest["timeline"]["ready_to_integrated_running"] is False
    assert latest["timeline"]["ready_to_integrated_seconds"] == 2700
    assert latest["timeline"]["stages"][-1]["phase"] == "integrated"
    lines = _attached_timeline(data, "lane-05")
    assert "統合時検証 2回・失敗 1回（" in lines[-1]
    assert "統合準備から統合まで 45分" in lines[-1]

    event = sup_dir / "events" / "2.md"
    reports = (lanes_dir / "reports").glob("lane-05-*.json")
    event.write_text("".join(f"報告: {path}\n" for path in reports), encoding="utf-8")
    os.utime(event, (now, now))
    (lanes_dir / "lane-05.json").unlink()
    recent = snapshot.collect(sup_dir, notes, now=now)["recent_integrated_lanes"]
    assert recent is not None
    (retired,) = recent
    assert retired["registration"] == "retired" and retired["timeline"]["ready_to_integrated_seconds"] == 2700
    assert retired["timeline"]["stages"][-1]["phase"] == "integrated"


@pytest.mark.parametrize(
    ("partial_offsets", "expected"),
    [
        ((600,), "lane-01"),
        ((1500,), "lane-09"),
        ((1500, 600), "lane-01"),
        ((10800,), "lane-09"),
        ((-1,), "lane-09"),
        ((600, -1), "lane-01"),
        ((), "lane-09"),
    ],
)
def test_snapshot_lists_the_latest_integration_first(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, partial_offsets: tuple[int, ...], expected: str
) -> None:
    notes, directory, now = _case(tmp_path, monkeypatch)
    monkeypatch.setattr(private_notes, "default_private_notes", lambda *_args: notes)
    lane_dir = lane_records.record_directory("/tmp/dotfiles/.git", "develop")
    record_path = lane_dir / "lane-01.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["selection"]["processed_wis"] = record["selection"]["lane_wis"][:1]
    record["integration"] = {"phase": "finalized"}
    record_path.write_text(json.dumps(record), encoding="utf-8")
    event = directory / "events" / "2.md"
    reports = lane_dir / "reports"
    paths = [reports / f"lane-01-{(now - age) * 10**9}-integrated.json" for age in partial_offsets]
    for path in paths:
        path.write_text("{}", encoding="utf-8")
    archived = reports / f"lane-09-{(now - 900) * 10**9}-integrated.json"
    event.write_text("".join(f"報告: {path}\n" for path in [archived, *paths]), encoding="utf-8")
    os.utime(event, (now - 600, now - 600))

    data = snapshot.collect(directory, notes, now=now)
    assert data["lanes"] is not None and data["recent_integrated_lanes"] is not None
    assert any(row["lane"] == "lane-01" for row in data["lanes"])
    recent = [row["lane"] for row in data["recent_integrated_lanes"]]
    assert recent[0] == expected and recent.count("lane-01") == int(any(0 <= age < 10800 for age in partial_offsets))
    body = "\n".join(_queue_lines(directory, notes, now))
    assert "通常1件（最古20261207-100550-001.md）" in body
    assert "20261207-100300-001.md" not in body
    assert _attached_timeline(data, expected)


def test_queue_reassessment_lists_every_kind_of_unassigned_work(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes, directory, now = _case(tmp_path, monkeypatch)
    monkeypatch.setattr(private_notes, "default_private_notes", lambda *_args: notes)
    monkeypatch.setattr(assignments, "lane_wis", dict)
    write_wi(
        notes / "2026" / "12" / "20261207-100010-001.md",
        frontmatter="target_repo: github.com/ak110/dotfiles\ntype: awi\nstate: processing",
        body="# 処理中",
    )
    write_wi(
        notes / "2026" / "12" / "20261207-100700-001.md",
        frontmatter="target_repo: github.com/ak110/dotfiles\ntype: uwi\nstate: inbox\nquestion_type: pre_approval",
        body="# 確認\n\n## 質問\n確認\n\n## 回答\nはい\n",
    )
    lines = _queue_lines(directory, notes, now)
    assert "回答済みUWI1件（最古20261207-100700-001.md）" in lines[0]
    assert len(lines) == 1
    assert "通常2件（最古20261207-100200-001.md）" in lines[0]
    assert "マージ用1件（最古20261207-100300-001.md）" in lines[0]


def test_queue_distinguishes_lane_assignment_before_processing(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes, directory, now = _case(tmp_path, monkeypatch)
    registered = frozenset({"20261207-100200-001.md", "20261207-100300-001.md"})
    monkeypatch.setattr(assignments, "lane_wis", lambda: {"lane": registered})
    (line,) = _queue_lines(directory, notes, now)
    assert "通常1件（最古20261207-100550-001.md）" in line
    assert all(name not in line for name in registered)
    monkeypatch.setattr(assignments, "lane_wis", lambda: None)
    queue = snapshot.scan_queue(notes, now, snapshot.scan_entries(notes))
    assert queue is not None and queue["unassigned"] is None, "レーンの登録を読めない時は0件と区別する"


def test_efficiency_linked_wi_persists_in_queue_until_started_or_closed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """効率の点検でつないだWIはinboxの間キュー再判定に毎回載り、判断置換や交代で消えず、着手・終了で消える。

    pyfltr: allow-comment
    """
    notes, directory, now = _case(tmp_path, monkeypatch)
    monkeypatch.setattr(assignments, "lane_wis", dict)
    target = "20261207-100200-001.md"

    parser = argparse.ArgumentParser()
    loop_cli.build_periodic_done_parser(parser)
    parsed = parser.parse_args(["efficiency", "--wi", target])
    assert parsed.jobs == ["efficiency"] and parsed.wi == target

    with pytest.raises(ValueError, match="efficiency"):
        periodic.record(directory, "orch-session-2", ["queue"], at=now, wi=target)
    with pytest.raises(ValueError, match="ファイル名"):
        periodic.record(directory, "orch-session-2", ["efficiency"], at=now, wi="2026/12/x.md")

    periodic.record(directory, "orch-session-2", ["efficiency"], at=now, wi=target)
    assert periodic.efficiency_wi(directory) == target

    # 段取りの書き直しやオーケストレーター交代後も載り続ける。  # pyfltr: allow-comment
    loop_judgment.update_lane_reason(directory, "orch-session-2", "段取りA")
    loop_judgment.update_lane_reason(directory, "orch-session-2", "段取りB")
    state_path = directory / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["orchestrator"] = "orch-session-3"
    state_path.write_text(json.dumps(state), encoding="utf-8")

    lines = _queue_lines(directory, notes, now)
    assert any(f"効率の点検でつないだWI: {target}（inbox）" in line for line in lines)

    wi_path = notes / "2026" / "12" / target
    for state_name in ("processing", "adopted", "rejected"):
        write_wi(wi_path, frontmatter=f"target_repo: github.com/ak110/dotfiles\ntype: awi\nstate: {state_name}", body="# 対象")
        after = _queue_lines(directory, notes, now)
        assert not any("効率の点検でつないだWI" in line for line in after)

    write_wi(wi_path, frontmatter="target_repo: github.com/ak110/dotfiles\ntype: awi\nstate: inbox", body="# 対象")
    periodic.record(directory, "orch-session-3", ["efficiency"], at=now + 10)
    assert periodic.efficiency_wi(directory) is None
    assert not any("効率の点検でつないだWI" in line for line in _queue_lines(directory, notes, now + 10))
