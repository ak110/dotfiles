"""処理量の判定と、キューの再判定の伝言へ添える未達の行・未割当の仕事の試験。  pyfltr: allow-comment"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import subprocess

import pytest

from agent_toolkit import atk as atk_cli
from agent_toolkit._atk import lane_records, status_resources
from agent_toolkit._atk.loop import cli as loop_cli
from agent_toolkit._atk.loop import judgment as loop_judgment
from agent_toolkit._atk.loop import periodic, periodic_commands, snapshot
from agent_toolkit._atk.serve import process_loop_status
from agent_toolkit._common import private_notes, state_paths
from agent_toolkit._testing.process_loop_snapshot_support import git, init_notes, setup_supervisor_and_lanes, write_wi


def _shortfall_case(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> tuple[pathlib.Path, pathlib.Path, int]:
    now = 1_796_640_000
    notes = init_notes(tmp_path, now)
    sup_dir = setup_supervisor_and_lanes(tmp_path, now, monkeypatch)
    monkeypatch.setattr(status_resources, "queue_pressure", lambda _now: None)
    monkeypatch.setattr(status_resources, "load_pressure", lambda: None)
    _plenty_of_backlog(monkeypatch)
    return notes, sup_dir, now


def _plenty_of_backlog(monkeypatch: pytest.MonkeyPatch) -> None:
    """レーンの工程の行を確かめる試験で、積み残しを多くして上限の60件を目標にする。  pyfltr: allow-comment"""
    monkeypatch.setattr(process_loop_status, "backlog_of", lambda *_args, **_kwargs: 100)


def _queue_lines(directory: pathlib.Path, notes: pathlib.Path, now: float) -> list[str]:
    entries = snapshot.scan_entries(notes)
    queue = snapshot.scan_queue(notes, now, entries)
    assert entries is not None and queue is not None and queue["unassigned"] is not None
    return snapshot.queue_lines(directory, queue, entries)


@pytest.mark.parametrize("old_report", [False, True])
def test_unleased_worker_remains_visible_after_a_partial_integration(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], old_report: bool
) -> None:
    notes, directory, now = _shortfall_case(tmp_path, monkeypatch)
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
    status = json.dumps({"attention": [], "unconfirmed": [], "repositories": []})
    monkeypatch.setattr(
        periodic_commands.children, "atk", lambda args, **_kwargs: subprocess.CompletedProcess(args, 0, status, "")
    )
    context = periodic_commands.Context(directory, "sup-session-1", now - 900, now, notes)
    notification = periodic_commands.execute("queue", context)
    assert notification.handoff and "直近に統合したレーン: lane-reused" in notification.text


def _goal(data: snapshot.Snapshot) -> str:
    return process_loop_status.target_text(data["windows"]["3h"]["adopted_non_merge"], data["backlog_non_merge_3h"])


def _attached_timeline(data: snapshot.Snapshot, lane_name: str) -> list[str]:
    assert data["recent_integrated_lanes"] is not None
    lane = next(lane for lane in data["recent_integrated_lanes"] if lane["lane"] == lane_name)
    expected = snapshot._timeline_lines(lane["timeline"])  # noqa: SLF001
    text = snapshot.format_text(data)
    assert all(line in text.splitlines() for line in expected), "同じ入力のsnapshotと同じ工程の行を示す"
    return [f"  {line}" for line in expected]


def test_shortfall_includes_recent_partial_integration_and_its_verification(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes, sup_dir, now = _shortfall_case(tmp_path, monkeypatch)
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
    counts: dict[str, int | None] = {}
    lines = snapshot.shortfall_lines(sup_dir, notes, now=now, counts=counts)
    assert counts == {"処理量": data["windows"]["3h"]["adopted_non_merge"], "未達": 1}

    assert data["lanes"] is not None and data["recent_integrated_lanes"] is not None
    assert [row["lane"] for row in data["recent_integrated_lanes"]] == ["lane-05"]
    active = next(row for row in data["lanes"] if row["lane"] == "lane-05")["timeline"]
    (latest,) = data["recent_integrated_lanes"]
    assert active["ready_to_integrated_running"] is True and active["ready_to_integrated_seconds"] == 900
    assert latest["timeline"]["ready_to_integrated_running"] is False
    assert latest["timeline"]["ready_to_integrated_seconds"] == 2700
    assert latest["timeline"]["stages"][-1]["phase"] == "integrated"
    assert lines == [
        f"  - 処理量: 3時間の非マージ採用 {data['windows']['3h']['adopted_non_merge']}件 / {_goal(data)}"
        "。直近に統合したレーン: lane-05",
        *_attached_timeline(data, "lane-05"),
    ]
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
    assert "統合準備から統合まで 45分" in snapshot.shortfall_lines(sup_dir, notes, now=now)[-1]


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
def test_snapshot_and_queue_choose_the_same_latest_integration(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, partial_offsets: tuple[int, ...], expected: str
) -> None:
    notes, directory, now = _shortfall_case(tmp_path, monkeypatch)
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
    body = "\n".join(_queue_lines(directory, notes, now) + snapshot.shortfall_lines(directory, notes, now=now))
    assert "通常1件（最古20261207-100550-001.md）" in body
    assert "20261207-100300-001.md" not in body
    assert f"直近に統合したレーン: {expected}" in body
    assert all(line in body.splitlines() for line in _attached_timeline(data, expected))
    actual_count = data["windows"]["3h"]["adopted_non_merge"]
    assert f"非マージ採用 {actual_count}件 / {_goal(data)}" in body


def test_shortfall_prefers_the_latest_integrated_lane(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes, sup_dir, now = _shortfall_case(tmp_path, monkeypatch)
    lanes_dir = lane_records.record_directory("/tmp/dotfiles/.git", "develop")
    (lanes_dir / "reports" / f"lane-02-{(now - 600) * 1_000_000_000}-integrated.json").write_text("{}", encoding="utf-8")

    data = snapshot.collect(sup_dir, notes, now=now)
    lines = snapshot.shortfall_lines(sup_dir, notes, now=now)

    assert lines[0].endswith("（未達）。直近に統合したレーン: lane-02")
    assert lines[1:] == _attached_timeline(data, "lane-02")
    assert "統合時検証 未記録" in lines[-1], "記録の無い統合時検証を0回にしない"


def test_status_snapshot_and_queue_message_share_the_supply_adjusted_target(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """古い仕事が残る時、status・snapshot・キューの再判定の伝言が同じ積み残しと判定で未達を示す。

    窓の中で依存先が採用された仕事、冷却期限が窓の中で明けた仕事、保留を解いた仕事、process-loop以外が押さえる仕事は数えない。
    窓の中で本文へ追記しただけの古い仕事は数える。
    pyfltr: allow-comment
    """
    now = 1_796_640_000
    notes = tmp_path / "private-notes"
    notes.mkdir()
    git(notes, "init", "-b", "main")
    month = notes / "2026" / "12"
    awi = "target_repo: github.com/ak110/dotfiles\ntype: awi"
    expired = datetime.datetime.fromtimestamp(now - 3600, tz=datetime.UTC).isoformat()
    items = {
        "20261207-010000-001.md": f"{awi}\nstate: inbox",
        "20261207-010000-002.md": f"{awi}\nstate: processing",
        "20261207-010000-003.md": f"{awi}\nstate: processing",
        "20261207-010000-004.md": f"{awi}\nstate: inbox\ndepends_on:\n- 20261207-010000-009.md",
        "20261207-010000-005.md": f"{awi}\nstate: inbox\ncooldown_until: '{expired}'",
        "20261207-010000-006.md": f"{awi}\nstate: inbox\nmerge_branch: feat/x",
        "20261207-010000-007.md": f"{awi}\nstate: hold",
        "20261207-010000-008.md": f"{awi}\nstate: inbox",
        "20261207-010000-009.md": f"{awi}\nstate: inbox",
    }
    for name, frontmatter in items.items():
        write_wi(month / name, frontmatter=frontmatter, body="# 古い仕事")
    stamps = {"GIT_AUTHOR_DATE": f"@{now - 5 * 3600}", "GIT_COMMITTER_DATE": f"@{now - 5 * 3600}"}
    git(notes, "add", ".")
    git(notes, "commit", "-m", "chore: add old items", env=stamps)
    write_wi(month / "20261207-010000-009.md", frontmatter=f"{awi}\nstate: adopted", body="# 依存先")
    git(notes, "add", ".")
    stamps = {"GIT_AUTHOR_DATE": f"@{now - 1200}", "GIT_COMMITTER_DATE": f"@{now - 1200}"}
    git(notes, "commit", "-m", "chore: process 20261207-010000-009.md (adopted)", env=stamps)
    write_wi(month / "20261207-160000-001.md", frontmatter=f"{awi}\nstate: inbox", body="# 新しい仕事")
    write_wi(month / "20261207-010000-007.md", frontmatter=f"{awi}\nstate: inbox", body="# 保留を解いた仕事")
    write_wi(month / "20261207-010000-008.md", frontmatter=f"{awi}\nstate: inbox", body="# 古い仕事\n\n観測を追記")
    git(notes, "add", ".")
    stamps = {"GIT_AUTHOR_DATE": f"@{now - 900}", "GIT_COMMITTER_DATE": f"@{now - 900}"}
    git(notes, "commit", "-m", "chore: add new item", env=stamps)
    monkeypatch.setattr(loop_judgment, "lane_wis", lambda: {"lane": frozenset({"20261207-010000-002.md"})})
    monkeypatch.setattr(status_resources, "queue_pressure", lambda _now: None)
    monkeypatch.setattr(status_resources, "load_pressure", lambda: None)
    sup_dir = tmp_path / "missing-sup"

    data = snapshot.collect(sup_dir, notes, now=now)
    loop_cli.print_throughput(notes, now)
    status_text = capsys.readouterr().out
    (line,) = snapshot.shortfall_lines(sup_dir, notes, now=now)

    assert (data["windows"]["3h"]["adopted_non_merge"], data["backlog_non_merge_3h"]) == (1, 3)
    assert data["verdict_non_merge_3h"] == "未達"
    goal = "目標60件、積み残し3件（未達）"
    assert f"非マージ採用 1件 / {goal}" in snapshot.format_text(data)
    assert f"直近3時間の{goal}" in status_text
    assert line.startswith(f"  - 処理量: 3時間の非マージ採用 1件 / {goal}。")

    for name in ("20261207-010000-001.md", "20261207-010000-002.md", "20261207-010000-008.md"):
        write_wi(month / name, frontmatter=f"{awi}\nstate: adopted", body="# 古い仕事")
    git(notes, "add", ".")
    stamps = {"GIT_AUTHOR_DATE": f"@{now - 600}", "GIT_COMMITTER_DATE": f"@{now - 600}"}
    git(notes, "commit", "-m", "chore: process 20261207-010000-001.md (adopted)", env=stamps)

    caught_up = snapshot.collect(sup_dir, notes, now=now)
    assert (caught_up["backlog_non_merge_3h"], caught_up["verdict_non_merge_3h"]) == (0, "供給分を処理済み")
    assert "非マージ採用 4件 / 目標60件、積み残し0件（供給分を処理済み）" in snapshot.format_text(caught_up)
    assert snapshot.shortfall_lines(sup_dir, notes, now=now) == [], "採用が60件未満でも古い仕事が残らなければ未達にしない"


def test_shortfall_without_any_lane_shows_figures_and_no_target(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1_796_640_000
    notes = init_notes(tmp_path, now)
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    sup_dir = tmp_path / "state" / "process-loop" / "supervisor"
    sup_dir.mkdir(parents=True)
    (sup_dir / "state.json").write_text(json.dumps({"supervisor_id": "sup-1"}), encoding="utf-8")
    _plenty_of_backlog(monkeypatch)

    assert snapshot.shortfall_lines(sup_dir, notes, now=now) == [
        "  - 処理量: 3時間の非マージ採用 2件 / 目標60件、積み残し100件（未達）。"
        "直近3時間に統合したレーンも稼働中のレーンも無い。"
    ]


def test_shortfall_distinguishes_unreadable_records_from_no_lane(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes, sup_dir, now = _shortfall_case(tmp_path, monkeypatch)
    (lane_records.record_directory("/tmp/other/.git", "develop")).mkdir(parents=True)
    (lane_records.record_directory("/tmp/other/.git", "develop") / "lane-09.json").write_text("{", encoding="utf-8")

    (lanes_unknown,) = snapshot.shortfall_lines(sup_dir, notes, now=now)
    (adoptions_unknown,) = snapshot.shortfall_lines(sup_dir, tmp_path / "missing-notes", now=now)

    assert "レーンの登録を読めず、工程別の所要は未取得" in lanes_unknown
    assert "atk wi process-loop snapshotで確かめる" in lanes_unknown
    assert "非マージ採用を取得できず" in adoptions_unknown
    assert "atk wi process-loop snapshotで確かめる" in adoptions_unknown


@pytest.mark.parametrize("state", ["欠損", "不正形式", "識別子なし"])
def test_shortfall_reports_unreadable_supervisor_state_as_unknown_not_as_no_lane(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """登録にレーンがあってもスーパーバイザーの状態を読めなければ、レーンなしと示さず未取得とsnapshotの案内を示す。

    pyfltr: allow-comment
    """
    notes, sup_dir, now = _shortfall_case(tmp_path, monkeypatch)
    assert snapshot.shortfall_lines(sup_dir, notes, now=now)[0].startswith("  - 処理量: 3時間の非マージ採用 2件")
    path = sup_dir / "state.json"
    if state == "欠損":
        path.unlink()
    elif state == "不正形式":
        path.write_text("{", encoding="utf-8")
    else:
        path.write_text(json.dumps({"last_wake_at": 0.0}), encoding="utf-8")

    (line,) = snapshot.shortfall_lines(sup_dir, notes, now=now)

    assert "未取得" in line and "atk wi process-loop snapshotで確かめる" in line
    assert "レーンも無い" not in line


@pytest.mark.parametrize("target", [2, 1])
def test_shortfall_is_empty_without_lane_scan_when_target_is_met(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, target: int
) -> None:
    """目標ちょうどと目標超過ではレーンを集計せず、伝言へ何も添えない。  pyfltr: allow-comment"""
    notes, sup_dir, now = _shortfall_case(tmp_path, monkeypatch)
    monkeypatch.setattr(process_loop_status, "TARGET_REGULAR_3H", target)

    def unexpected(*_args: object) -> None:
        raise AssertionError("目標を満たす時はレーンを集計しない")

    monkeypatch.setattr(snapshot, "_collect_lanes", unexpected)
    assert snapshot.shortfall_lines(sup_dir, notes, now=now) == []


def test_queue_reassessment_includes_work_and_temporary_reset_even_at_target(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes, directory, now = _shortfall_case(tmp_path, monkeypatch)
    monkeypatch.setattr(private_notes, "default_private_notes", lambda *_args: notes)
    monkeypatch.setattr(process_loop_status, "TARGET_REGULAR_3H", 1)
    monkeypatch.setattr(loop_judgment, "lane_wis", dict)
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
    assert snapshot.recovery_lines(directory) == []
    directive = "臨時回復: Codex 13時、08:11残38%、08:37残37%"
    key = loop_judgment.add_directive(directory, "orch-session-2", directive)
    assert directive in snapshot.recovery_lines(directory)[0]
    loop_judgment.release_directive(directory, "orch-session-2", key)
    assert snapshot.recovery_lines(directory) == []


def test_queue_distinguishes_lane_assignment_before_processing(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes, directory, now = _shortfall_case(tmp_path, monkeypatch)
    monkeypatch.setattr(process_loop_status, "TARGET_REGULAR_3H", 1)
    registered = frozenset({"20261207-100200-001.md", "20261207-100300-001.md"})
    monkeypatch.setattr(loop_judgment, "lane_wis", lambda: {"lane": registered})
    (line,) = _queue_lines(directory, notes, now)
    assert "通常1件（最古20261207-100550-001.md）" in line
    assert all(name not in line for name in registered)
    monkeypatch.setattr(loop_judgment, "lane_wis", lambda: None)
    queue = snapshot.scan_queue(notes, now, snapshot.scan_entries(notes))
    assert queue is not None and queue["unassigned"] is None, "レーンの登録を読めない時は0件と区別する"


def test_efficiency_linked_wi_persists_in_queue_until_started_or_closed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """効率の点検でつないだWIはinboxの間キュー再判定に毎回載り、判断置換や交代で消えず、着手・終了で消える。

    pyfltr: allow-comment
    """
    notes, directory, now = _shortfall_case(tmp_path, monkeypatch)
    monkeypatch.setattr(process_loop_status, "TARGET_REGULAR_3H", 1)
    monkeypatch.setattr(loop_judgment, "lane_wis", dict)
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

    # 判断記録の追加・置換やオーケストレーター交代後も載り続ける。  # pyfltr: allow-comment
    first_dir = loop_judgment.add_directive(directory, "orch-session-2", "判断A")
    loop_judgment.replace_directive(directory, "orch-session-2", first_dir, "判断B")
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
