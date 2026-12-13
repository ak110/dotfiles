from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import subprocess
from typing import Any

import pytest

from agent_toolkit import atk as atk_cli
from agent_toolkit._atk import lane_records, status_resources
from agent_toolkit._atk.loop import cli as loop_cli
from agent_toolkit._atk.loop import judgment as loop_judgment
from agent_toolkit._atk.loop import periodic, snapshot, supervisor
from agent_toolkit._atk.loop.runner import AgentsOperations
from agent_toolkit._atk.loop.supervisor_test import FakeOps
from agent_toolkit._atk.serve import process_loop_status
from agent_toolkit._atk.wi import lease
from agent_toolkit._common import private_notes, state_paths


def _git(repo: pathlib.Path, *args: str, env: dict[str, str] | None = None) -> None:
    merged = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        **(env or {}),
    }
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, env=merged)


def _write_wi(path: pathlib.Path, *, frontmatter: str, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{frontmatter.strip()}\n---\n\n{body}\n", encoding="utf-8")


def _init_notes(tmp_path: pathlib.Path, now: int) -> pathlib.Path:
    notes = tmp_path / "private-notes"
    notes.mkdir()
    _git(notes, "init", "-b", "main")
    month = notes / "2026" / "12"

    normal_adopted = month / "20261207-100000-001.md"
    _write_wi(
        normal_adopted,
        frontmatter="target_repo: github.com/ak110/dotfiles\ntype: awi\nstate: inbox",
        body="# 通常AWI",
    )
    _git(notes, "add", ".")
    _git(
        notes,
        "commit",
        "-m",
        "chore: add normal",
        env={"GIT_AUTHOR_DATE": f"@{now - 3600}", "GIT_COMMITTER_DATE": f"@{now - 3600}"},
    )
    _write_wi(
        normal_adopted,
        frontmatter="target_repo: github.com/ak110/dotfiles\ntype: awi\nstate: adopted",
        body="# 通常AWI",
    )
    _git(notes, "add", ".")
    _git(
        notes,
        "commit",
        "-m",
        "chore: process 20261207-100000-001.md (adopted)",
        env={"GIT_AUTHOR_DATE": f"@{now - 1200}", "GIT_COMMITTER_DATE": f"@{now - 1200}"},
    )

    merge_adopted = month / "20261207-100100-001.md"
    _write_wi(
        merge_adopted,
        frontmatter="target_repo: github.com/ak110/dotfiles\ntype: awi\nstate: adopted\nmerge_branch: feat/sample",
        body="# マージ用AWI",
    )
    _git(notes, "add", ".")
    _git(
        notes,
        "commit",
        "-m",
        "chore: process 20261207-100100-001.md (adopted)",
        env={"GIT_AUTHOR_DATE": f"@{now - 7200}", "GIT_COMMITTER_DATE": f"@{now - 7200}"},
    )

    uwi_adopted = month / "20261207-100150-001.md"
    _write_wi(
        uwi_adopted,
        frontmatter="target_repo: github.com/ak110/dotfiles\ntype: uwi\nstate: adopted\nquestion_type: report",
        body="# 採用済みUWI",
    )
    _git(notes, "add", ".")
    _git(
        notes,
        "commit",
        "-m",
        "chore: process 20261207-100150-001.md (adopted)",
        env={"GIT_AUTHOR_DATE": f"@{now - 900}", "GIT_COMMITTER_DATE": f"@{now - 900}"},
    )

    _write_wi(
        month / "20261207-100200-001.md",
        frontmatter="target_repo: github.com/ak110/dotfiles\ntype: awi\nstate: inbox",
        body="# 着手可能通常AWI",
    )
    _write_wi(
        month / "20261207-100300-001.md",
        frontmatter="target_repo: github.com/ak110/dotfiles\ntype: awi\nstate: inbox\nmerge_branch: feat/pending",
        body="# 着手可能マージ用AWI",
    )
    _write_wi(
        month / "20261207-100400-001.md",
        frontmatter="target_repo: github.com/ak110/dotfiles\ntype: awi\nstate: hold\nmerge_branch: feat/held",
        body="# 保留マージ用AWI",
    )
    _write_wi(
        month / "20261207-100500-001.md",
        frontmatter=(
            "target_repo: github.com/ak110/dotfiles\ntype: awi\nstate: inbox\ncooldown_until: '2026-12-10T00:00:00+00:00'"
        ),
        body="# 未来の冷却期限付きAWI",
    )
    _write_wi(
        month / "20261207-100550-001.md",
        frontmatter=(
            "target_repo: github.com/ak110/dotfiles\ntype: awi\nstate: inbox\ncooldown_until: '2026-12-01T00:00:00+00:00'"
        ),
        body="# 期限切れの冷却期限付きAWI",
    )
    _write_wi(
        month / "20261207-100600-001.md",
        frontmatter="target_repo: github.com/ak110/dotfiles\ntype: uwi\nstate: inbox\nquestion_type: pre_approval",
        body="# 未回答UWI\n\n## 質問\n確認\n\n## 回答\n",
    )
    _git(notes, "add", ".")
    _git(
        notes,
        "commit",
        "-m",
        "chore: add active items",
        env={"GIT_AUTHOR_DATE": f"@{now - 600}", "GIT_COMMITTER_DATE": f"@{now - 600}"},
    )
    return notes


def _setup_supervisor_and_lanes(tmp_path: pathlib.Path, now: int, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    state_root = tmp_path / "state"
    monkeypatch.setattr(state_paths, "state_dir", lambda: state_root)
    sup_dir = state_root / "process-loop" / "supervisor"
    sup_dir.mkdir(parents=True)
    events_dir = sup_dir / "events"
    events_dir.mkdir()
    event_body = events_dir / "1.md"
    event_body.write_text("turn ended", encoding="utf-8")
    os.utime(event_body, (now - 1800, now - 1800))

    supervisor_id = "sup-session-1"
    state = {
        "supervisor_id": supervisor_id,
        "orchestrator": "orch-session-2",
        "generation": 2,
        "last_wake_at": now - 3900,
        "pending": [
            {"id": "end-1", "session": "worker-1", "status": "completed", "body": str(event_body)},
            {"id": f"msg-{(now - 600) * 1_000_000_000}-1234", "text": "b"},
        ],
        "orchestrators": [
            {"session_id": "orch-session-1", "started_at": now - 9000, "predecessor": None},
            {"session_id": "orch-session-2", "started_at": now - 900, "predecessor": "orch-session-1"},
        ],
    }
    (sup_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")

    lanes_dir = lane_records.record_directory("/tmp/dotfiles/.git", "develop")
    lanes_dir.mkdir(parents=True)

    # 持ち主は割当のWIのリースで決まる。lane-04だけ別の会話がリースを持つ。  # pyfltr: allow-comment
    def current_leases(_notes: pathlib.Path, names: list[str]) -> dict[str, lease.Holder]:
        return {
            name: lease.Owner(
                id=name,
                host=lease.host_name(),
                kind=lease.Kind.PROCESS_LOOP,
                session="other-supervisor" if name == "20261207-100400-001.md" else supervisor_id,
                process=None,
                acquired=datetime.datetime.fromtimestamp(now, tz=datetime.UTC),
            )
            for name in names
            if name != "20261207-100700-001.md"
        }

    monkeypatch.setattr(lease, "current_leases", current_leases)
    reports_dir = lanes_dir / "reports"
    reports_dir.mkdir()

    started_iso = datetime.datetime.fromtimestamp(now - 5400, tz=datetime.UTC).isoformat()
    active_record = {
        "lane": "lane-01",
        "repo": "/tmp/dotfiles",
        "branch": "process-wi-lane-01",
        "base_branch": "develop",
        "selection": {"lane_wis": ["20261207-100200-001.md", "20261207-100300-001.md"]},
        "lane_started_at": started_iso,
        "ready": True,
    }
    (lanes_dir / "lane-01.json").write_text(json.dumps(active_record), encoding="utf-8")
    (reports_dir / f"lane-01-{(now - 2400) * 1_000_000_000}-integration_ready.json").write_text("{}", encoding="utf-8")
    (reports_dir / f"lane-01-{(now - 300) * 1_000_000_000}-integration_ready.json").write_text("{}", encoding="utf-8")
    (reports_dir / f"lane-01-extra-{(now - 10) * 1_000_000_000}-plan_ready.json").write_text("{}", encoding="utf-8")

    finalized_record = {
        "lane": "lane-02",
        "repo": "/tmp/dotfiles",
        "branch": "process-wi-lane-02",
        "base_branch": "develop",
        "selection": {"lane_wis": ["20261207-100000-001.md"], "processed_wis": ["20261207-100000-001.md"]},
        "lane_started_at": started_iso,
        "ready": True,
        "integration": {"phase": "finalized"},
    }
    (lanes_dir / "lane-02.json").write_text(json.dumps(finalized_record), encoding="utf-8")

    recovered_record = {
        "lane": "lane-03",
        "repo": "/tmp/dotfiles",
        "branch": "process-wi-lane-03",
        "base_branch": "develop",
        "selection": {"lane_wis": ["20261207-100200-001.md"]},
        "lane_started_at": started_iso,
        "ready": True,
        "recovery": {"phase": "done"},
    }
    (lanes_dir / "lane-03.json").write_text(json.dumps(recovered_record), encoding="utf-8")

    foreign_record = {
        **active_record,
        "lane": "lane-04",
        "branch": "process-wi-lane-04",
        "selection": {"lane_wis": ["20261207-100400-001.md"]},
    }
    (lanes_dir / "lane-04.json").write_text(json.dumps(foreign_record), encoding="utf-8")
    return sup_dir


def test_collect_and_format_snapshot(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1_796_640_000
    notes = _init_notes(tmp_path, now)
    sup_dir = _setup_supervisor_and_lanes(tmp_path, now, monkeypatch)
    monkeypatch.setattr(status_resources, "queue_pressure", lambda _now: (2, 3, 950.0))
    monkeypatch.setattr(status_resources, "load_pressure", lambda: (12.5, 6))

    data = snapshot.collect(sup_dir, notes, now=now)

    assert not (tmp_path / "state" / "serve" / "wi-entry-index.json").exists()
    assert data["supervisor"]["running"] is False
    assert data["supervisor"]["generation"] == 2
    assert data["supervisor"]["last_wake_age_seconds"] == 3900
    assert data["supervisor"]["pending_count"] == 2
    assert data["supervisor"]["oldest_pending_age_seconds"] == 1800

    assert data["windows"]["30m"]["adopted_total"] == 2
    assert data["windows"]["30m"]["adopted_non_merge"] == 2
    assert data["windows"]["30m"]["rotations"] == 1
    assert data["windows"]["3h"]["adopted_total"] == 3
    assert data["windows"]["3h"]["adopted_non_merge"] == 2
    assert data["windows"]["3h"]["rotations"] == 1

    assert data["queue"]["ready"] == 3
    assert data["queue"]["merge"] == {"ready": 1, "hold": 1, "processing": 0}
    assert data["queue"]["hold"] == 1
    assert data["queue"]["cooldown"] == 1
    assert data["queue"]["unanswered_uwi"] == 1

    assert len(data["lanes"]) == 1
    lane = data["lanes"][0]
    assert lane["lane"] == "lane-01"
    assert lane["repo"] == "dotfiles"
    assert lane["wi_count"] == 2
    assert lane["age_seconds"] == 5400
    assert lane["latest_report_phase"] == "integration_ready"
    assert lane["latest_report_age_seconds"] == 300
    assert lane["integration_ready"] is True
    assert lane["integration_ready_count"] == 2

    assert data["resources"]["verification_queue"] == {"capacity": 2, "waiting": 3, "oldest_wait_seconds": 950}
    assert data["resources"]["cpu_load"] == {"load1": 12.5, "cpus": 6}

    text = snapshot.format_text(data)
    assert f"スーパーバイザー: このホスト（{data['supervisor']['host']}）で停止（第2世代" in text
    assert "非マージ採用 2件 / 目標60件" in text
    assert "選定候補 3件（依存先と一緒に処理できるWIを含む）" in text
    assert "未達積残 2件（最古 30分前）" in text
    assert "統合待ち" in text
    assert "統合準備2回" in text
    assert "load1 12.50 / 6コア" in text


def test_integration_queue_and_snapshot_use_the_same_lane_owner(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1_796_640_000
    notes = _init_notes(tmp_path, now)
    supervisor = _setup_supervisor_and_lanes(tmp_path, now, monkeypatch)
    lanes = lane_records.record_directory("/tmp/dotfiles/.git", "develop")
    record = json.loads((lanes / "lane-01.json").read_text(encoding="utf-8"))
    reports = lanes / "reports"
    latest = reports / f"lane-01-{(now - 300) * 1_000_000_000}-integration_ready.json"

    def ready(name: str) -> str:
        return json.dumps(
            {"lane_id": name, "phase": "integration_ready", "head": "a" * 40, "merge": True, "summary": "準備済み"}
        )

    latest.write_text(ready("lane-01"), encoding="utf-8")
    for name, wis in {
        "lane-04": ["20261207-100200-001.md", "20261207-100400-001.md"],
        "lane-05": ["20261207-100300-001.md"],
        "lane-06": ["20261207-100700-001.md"],
    }.items():
        candidate = {**record, "lane": name, "branch": f"branch-{name}", "selection": {"lane_wis": wis}}
        (lanes / f"{name}.json").write_text(json.dumps(candidate), encoding="utf-8")
        (reports / f"{name}-{now * 1_000_000_000}-integration_ready.json").write_text(ready(name), encoding="utf-8")

    operations = AgentsOperations(supervisor)
    operations.supervisor_id = "sup-session-1"
    assert operations.integration_queue() == [("/tmp/dotfiles", "develop", ["lane-01", "lane-05"])]
    assert {row["lane"] for row in snapshot.collect(supervisor, notes, now=now)["lanes"]} == {"lane-01", "lane-05"}


def test_snapshot_and_status_count_adoptions_with_one_definition(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """同じ採用履歴で、snapshotとstatusの採用件数と目標値が一致する（UWIとマージ用AWIの扱いを含む）。  pyfltr: allow-comment"""
    now = 1_796_640_000
    notes = _init_notes(tmp_path, now)
    monkeypatch.setattr(status_resources, "queue_pressure", lambda _now: None)
    monkeypatch.setattr(status_resources, "load_pressure", lambda: None)

    data = snapshot.collect(tmp_path / "missing-sup", notes, now=now)
    loop_cli.print_throughput(notes, now)
    status_text = capsys.readouterr().out

    long, short = data["windows"]["3h"], data["windows"]["30m"]
    assert (
        f"採用（マージ用AWIを除く）: 直近3時間 {long['adopted_non_merge']}件、直近30分 {short['adopted_non_merge']}件"
        f"（マージ用AWIを含めると直近3時間 {long['adopted_total']}件）、目標 直近3時間 {data['target_non_merge_3h']}件"
    ) in status_text
    assert long["adopted_total"] != long["adopted_non_merge"], "マージ用AWIの除外が働く履歴で比べる"


def test_recently_integrated_lanes_are_listed_with_timeline(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1_796_640_000
    sup_dir = _setup_supervisor_and_lanes(tmp_path, now, monkeypatch)
    monkeypatch.setattr(status_resources, "queue_pressure", lambda _now: None)
    monkeypatch.setattr(status_resources, "load_pressure", lambda: None)
    lanes_dir = lane_records.record_directory("/tmp/dotfiles/.git", "develop")
    (lanes_dir / "reports" / f"lane-02-{(now - 600) * 1_000_000_000}-integrated.json").write_text("{}", encoding="utf-8")
    old = json.loads((lanes_dir / "lane-02.json").read_text(encoding="utf-8"))
    old["lane"] = "lane-05"
    old["integration"] = {"phase": "finalized", "finalization_values": {"completed_at": "2026-12-07T00:00:00+00:00"}}
    (lanes_dir / "lane-05.json").write_text(json.dumps(old), encoding="utf-8")

    data = snapshot.collect(sup_dir, tmp_path / "missing-notes", now=now)

    assert [lane["lane"] for lane in data["lanes"]] == ["lane-01"]
    assert [lane["lane"] for lane in data["recent_integrated_lanes"]] == ["lane-02"], "3時間より前の統合は出さない"
    recent = data["recent_integrated_lanes"][0]
    assert recent["timeline"]["integrated_at"] == now - 600
    text = snapshot.format_text(data)
    assert "直近3時間に統合したレーン(1本):" in text
    assert "起動から統合まで 1時間20分" in text
    assert "  段階: 起動 " in text


def test_last_wake_zero_treated_as_unknown(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sup_dir = tmp_path / "sup"
    sup_dir.mkdir()
    (sup_dir / "state.json").write_text(json.dumps({"last_wake_at": 0.0, "pending": []}), encoding="utf-8")
    monkeypatch.setattr(status_resources, "queue_pressure", lambda _now: None)
    monkeypatch.setattr(status_resources, "load_pressure", lambda: None)

    data = snapshot.collect(sup_dir, tmp_path / "missing-notes", now=1_796_640_000)

    assert data["supervisor"]["last_wake_at"] is None
    assert data["supervisor"]["last_wake_age_seconds"] is None
    assert "最終起こし 不明" in snapshot.format_text(data)


def test_collect_fail_open_when_missing(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(status_resources, "queue_pressure", lambda _now: None)
    monkeypatch.setattr(status_resources, "load_pressure", lambda: None)

    data = snapshot.collect(tmp_path / "missing-sup", tmp_path / "missing-notes", now=1_796_640_000)

    assert data["supervisor"]["running"] is False
    assert data["supervisor"]["pending_count"] == 0
    assert data["windows"]["3h"]["adopted_total"] is None
    assert data["windows"]["3h"]["adopted_non_merge"] is None
    assert data["queue"] is None
    assert data["lanes"] == []
    text = snapshot.format_text(data)
    assert "キュー: 取得不能" in text


def test_cli_parser_and_cmd_snapshot_json(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser = atk_cli._build_parser("wi")
    parsed = parser.parse_args(["wi", "process-loop", "snapshot", "--json"])
    assert parsed.process_loop_subcommand == "snapshot"
    assert parsed.json is True

    monkeypatch.setattr(
        snapshot,
        "collect",
        lambda: {
            "at": 1.0,
            "target_non_merge_3h": 60,
            "supervisor": {
                "running": False,
                "orchestrator": None,
                "generation": None,
                "supervisor_id": None,
                "last_wake_at": None,
                "last_wake_age_seconds": None,
                "pending_count": 0,
                "oldest_pending_age_seconds": None,
            },
            "windows": {
                "30m": {"adopted_total": 0, "adopted_non_merge": 0, "added": 0, "rotations": 0},
                "3h": {"adopted_total": 0, "adopted_non_merge": 0, "added": 0, "rotations": 0},
            },
            "queue": None,
            "lanes": [],
            "resources": {"verification_queue": None, "cpu_load": None},
        },
    )
    assert loop_cli.cmd_snapshot(argparse.Namespace(json=True)) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["target_non_merge_3h"] == 60


def test_unreadable_lane_registration_makes_lanes_unknown(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1_796_640_000
    sup_dir = _setup_supervisor_and_lanes(tmp_path, now, monkeypatch)
    (lane_records.record_directory("/tmp/other/.git", "develop")).mkdir(parents=True)
    (lane_records.record_directory("/tmp/other/.git", "develop") / "lane-09.json").write_text("{", encoding="utf-8")
    monkeypatch.setattr(status_resources, "queue_pressure", lambda _now: None)
    monkeypatch.setattr(status_resources, "load_pressure", lambda: None)

    data = snapshot.collect(sup_dir, tmp_path / "missing-notes", now=now)

    assert data["lanes"] is None, "読めない登録があれば0本と区別して取得不能にする"


@pytest.mark.parametrize(
    ("pending", "expected"),
    [
        # 2026-12-08 00:51の滞留: 交代でlast_wake_atが進んでも最古の項目の経過で途絶が分かる。  pyfltr: allow-comment
        (
            [
                {"id": "audit-1", "audit": "なし", "quiet": True, "queued_at": 0.0},
                {"id": "msg-3", "text": "x", "queued_at": 100.0},
            ],
            4700,
        ),
        # 伝言の無い監査結果だけが残る状態は途絶でない。  pyfltr: allow-comment
        ([{"id": "audit-1", "audit": "なし", "quiet": True, "queued_at": 0.0}], None),
    ],
)
def test_oldest_pending_age_counts_only_items_to_deliver(
    tmp_path: pathlib.Path, pending: list[dict[str, object]], expected: int | None
) -> None:
    summary = snapshot._supervisor_summary(tmp_path, {"pending": pending, "last_wake_at": 4500.0}, 4800.0)
    assert summary["oldest_pending_age_seconds"] == expected
    assert summary["pending_count"] == len(pending) - 1


def test_retired_lanes_are_rebuilt_from_supervisor_events(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """回収で所有登録と報告が消えたレーンも、events/の返却の「報告:」の行から直近3時間の統合に数える。  pyfltr: allow-comment

    2026-12-08 09:49、09:06と09:44に統合したレーンが回収の後に一覧から消え、律速の判定に所要を添えられなかった。
    """
    now = 1_796_640_000
    sup_dir = _setup_supervisor_and_lanes(tmp_path, now, monkeypatch)
    monkeypatch.setattr(status_resources, "queue_pressure", lambda _now: None)
    monkeypatch.setattr(status_resources, "load_pressure", lambda: None)
    gone = tmp_path / "state" / "lanes" / "x" / "reports"

    def event(name: str, phase: str, offset: int, label: str) -> None:
        path = sup_dir / "events" / name
        path.write_text(f"{label}\n報告: {gone}/lane-09-{(now - offset) * 1_000_000_000}-{phase}.json\n", encoding="utf-8")
        os.utime(path, (now - offset, now - offset))

    event("2.md", "plan_ready", 7200, "計画作成完了")
    event("3.md", "integration_ready", 3600, "統合準備完了")
    event("4.md", "integrated", 600, "統合完了")
    old = sup_dir / "events" / "5.md"
    old.write_text(f"統合完了\n報告: {gone}/lane-08-{(now - 20000) * 1_000_000_000}-integrated.json\n", encoding="utf-8")
    os.utime(old, (now - 20000, now - 20000))
    registered = sup_dir / "events" / "6.md"
    registered.write_text(
        f"統合準備完了\n報告: {gone}/lane-01-{(now - 300) * 1_000_000_000}-integration_ready.json\n", encoding="utf-8"
    )

    data = snapshot.collect(sup_dir, tmp_path / "missing-notes", now=now)

    assert [lane["lane"] for lane in data["recent_integrated_lanes"]] == ["lane-09"], "3時間より前と登録の残るレーンは足さない"
    retired = data["recent_integrated_lanes"][0]
    assert retired["registration"] == "retired"
    assert retired["timeline"]["integrated_at"] == now - 600
    assert retired["timeline"]["ready_to_integrated_seconds"] == 3000
    assert [stage["phase"] for stage in retired["timeline"]["stages"]] == [
        "started",
        "plan_ready",
        "integration_ready",
        "integrated",
    ]
    text = snapshot.format_text(data)
    assert "- lane-09 [登録回収済み] WI ?件 / " in text
    assert "起動から統合まで 未記録" in text
    assert "統合準備から統合まで 50分" in text


def test_retired_lane_without_ready_report_shows_unrecorded_counts(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """統合の報告だけが残る回収済みレーンは、統合時刻を示し、統合準備とレビューの回数を未記録とする。  pyfltr: allow-comment"""
    now = 1_796_640_000
    sup_dir = _setup_supervisor_and_lanes(tmp_path, now, monkeypatch)
    monkeypatch.setattr(status_resources, "queue_pressure", lambda _now: None)
    monkeypatch.setattr(status_resources, "load_pressure", lambda: None)
    gone = tmp_path / "state" / "lanes" / "x" / "reports"
    path = sup_dir / "events" / "2.md"
    path.write_text(f"統合完了\n報告: {gone}/lane-09-{(now - 600) * 1_000_000_000}-integrated.json\n", encoding="utf-8")
    os.utime(path, (now - 600, now - 600))

    data = snapshot.collect(sup_dir, tmp_path / "missing-notes", now=now)

    (retired,) = data["recent_integrated_lanes"]
    assert retired["timeline"]["integrated_at"] == now - 600
    assert retired["integration_ready_count"] is None
    assert retired["timeline"]["integration_ready_count"] is None
    assert retired["timeline"]["review_count"] is None
    text = snapshot.format_text(data)
    assert "統合準備 未記録 / " in text
    assert "実行レビュー 未記録" in text
    assert "統合準備 0回" not in text and "実行レビュー 0回" not in text


def test_partially_integrated_lane_with_remaining_wis_is_counted_as_active(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1_796_640_000
    notes = _init_notes(tmp_path, now)
    sup_dir = _setup_supervisor_and_lanes(tmp_path, now, monkeypatch)
    monkeypatch.setattr(status_resources, "queue_pressure", lambda _now: (2, 3, 950.0))
    monkeypatch.setattr(status_resources, "load_pressure", lambda: (12.5, 6))
    lanes_dir = lane_records.record_directory("/tmp/dotfiles/.git", "develop")
    started_iso = datetime.datetime.fromtimestamp(now - 5400, tz=datetime.UTC).isoformat()
    partial_record = {
        "lane": "lane-05",
        "repo": "/tmp/dotfiles",
        "branch": "process-wi-lane-05",
        "base_branch": "develop",
        "selection": {
            "lane_wis": ["20261207-100500-001.md", "20261207-100600-001.md"],
            "processed_wis": ["20261207-100500-001.md"],
        },
        "lane_started_at": started_iso,
        "ready": True,
        "integration": {"phase": "finalized"},
    }
    (lanes_dir / "lane-05.json").write_text(json.dumps(partial_record), encoding="utf-8")

    data = snapshot.collect(sup_dir, notes, now=now)

    assert sorted(lane["lane"] for lane in data["lanes"]) == ["lane-01", "lane-05"]
    lane = next(lane for lane in data["lanes"] if lane["lane"] == "lane-05")
    assert lane["wi_count"] == 2
    judged = loop_judgment.lane_wis()
    assert judged is not None
    judged_lanes = {pathlib.Path(key.rsplit(":", 1)[0]).stem for key in judged}
    assert "lane-05" in judged_lanes
    assert "lane-02" not in judged_lanes


def test_integrating_lane_after_releasing_leases_is_counted_as_active(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2026-12-08、統合中でWIのリースを外したレーンが「レーン: 0本」に数えられなかった。  pyfltr: allow-comment"""
    now = 1_796_640_000
    notes = _init_notes(tmp_path, now)
    sup_dir = _setup_supervisor_and_lanes(tmp_path, now, monkeypatch)
    monkeypatch.setattr(status_resources, "queue_pressure", lambda _now: (2, 3, 950.0))
    monkeypatch.setattr(status_resources, "load_pressure", lambda: (12.5, 6))
    lanes_dir = lane_records.record_directory("/tmp/dotfiles/.git", "develop")
    started_iso = datetime.datetime.fromtimestamp(now - 5400, tz=datetime.UTC).isoformat()
    integrating = {
        "lane": "lane-06",
        "repo": "/tmp/dotfiles",
        "branch": "process-wi-lane-06",
        "base_branch": "develop",
        "selection": {"lane_wis": ["20261207-100700-001.md"]},
        "lane_started_at": started_iso,
        "ready": True,
        "integration": {"phase": "merging"},
    }
    (lanes_dir / "lane-06.json").write_text(json.dumps(integrating), encoding="utf-8")
    data = snapshot.collect(sup_dir, notes, now=now)

    lane = next((lane for lane in data["lanes"] if lane["lane"] == "lane-06"), None)
    assert lane is not None and lane["wi_count"] == 1, "統合を終えるまで処理中に数える"
    assert "lane-02" not in [lane["lane"] for lane in data["lanes"]], "全て処置して統合したレーンは数えない"


def _shortfall_case(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> tuple[pathlib.Path, pathlib.Path, int]:
    now = 1_796_640_000
    notes = _init_notes(tmp_path, now)
    sup_dir = _setup_supervisor_and_lanes(tmp_path, now, monkeypatch)
    monkeypatch.setattr(status_resources, "queue_pressure", lambda _now: None)
    monkeypatch.setattr(status_resources, "load_pressure", lambda: None)
    return notes, sup_dir, now


def _attached_timeline(data: dict[str, Any], key: str, lane_name: str) -> list[str]:
    lane = next(lane for lane in data[key] if lane["lane"] == lane_name)
    expected = snapshot._timeline_lines(lane["timeline"])  # noqa: SLF001  # pylint: disable=protected-access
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
    lines = snapshot.shortfall_lines(sup_dir, notes, now=now)

    assert [row["lane"] for row in data["recent_integrated_lanes"]] == ["lane-05"]
    active = next(row for row in data["lanes"] if row["lane"] == "lane-05")["timeline"]
    (latest,) = data["recent_integrated_lanes"]
    assert active["ready_to_integrated_running"] is True and active["ready_to_integrated_seconds"] == 900
    assert latest["timeline"]["ready_to_integrated_running"] is False
    assert latest["timeline"]["ready_to_integrated_seconds"] == 2700
    assert latest["timeline"]["stages"][-1]["phase"] == "integrated"
    assert lines == [
        f"  - 処理量: 3時間の非マージ採用 {data['windows']['3h']['adopted_non_merge']}件 / 目標{data['target_non_merge_3h']}件"
        "（未達）。直近に統合したレーン: lane-05",
        *_attached_timeline(data, "recent_integrated_lanes", "lane-05"),
    ]
    assert "統合時検証 2回・失敗 1回（" in lines[-1]
    assert "統合準備から統合まで 45分" in lines[-1]

    event = sup_dir / "events" / "2.md"
    reports = (lanes_dir / "reports").glob("lane-05-*.json")
    event.write_text("".join(f"報告: {path}\n" for path in reports), encoding="utf-8")
    os.utime(event, (now, now))
    (lanes_dir / "lane-05.json").unlink()
    (retired,) = snapshot.collect(sup_dir, notes, now=now)["recent_integrated_lanes"]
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

    ops = FakeOps(tmp_path)
    actual = AgentsOperations(directory)
    monkeypatch.setattr(ops, "throughput_shortfall", actual.throughput_shortfall)
    sv = supervisor.Supervisor(directory, ops)
    sv.state.pending.clear()
    orchestrator = sv.state.orchestrator
    assert orchestrator is not None
    ops.status[orchestrator] = "running"
    periodic.record(directory, orchestrator, list(periodic.KEYS), at=now - periodic.INTERVAL_SECONDS)
    ops.end("worker", recipient=sv.state.supervisor_id)
    sv.step(now - 1, "gen-1")
    assert not ops.sent
    assert len(sv.state.pending) == 1 and sv.state.pending[0]["queued_at"] == now - 1
    sv.step(now, "gen-1")
    assert len(ops.sent) == 1

    data = snapshot.collect(directory, notes, now=now)
    assert any(row["lane"] == "lane-01" for row in data["lanes"])
    recent = [row["lane"] for row in data["recent_integrated_lanes"]]
    assert recent[0] == expected and recent.count("lane-01") == int(any(0 <= age < 10800 for age in partial_offsets))
    body = ops.sent[-1][1]
    assert "通常1件（最古20261207-100550-001.md）" in body
    assert "20261207-100300-001.md" not in body
    assert f"直近に統合したレーン: {expected}" in body
    assert all(line in body.splitlines() for line in _attached_timeline(data, "recent_integrated_lanes", expected))
    actual_count = data["windows"]["3h"]["adopted_non_merge"]
    assert f"非マージ採用 {actual_count}件 / 目標{data['target_non_merge_3h']}件" in body

    periodic.record(directory, orchestrator, list(periodic.KEYS), at=now + 1)
    ops.end("worker-next", recipient=sv.state.supervisor_id)
    sv.step(now + 2, "gen-1")
    assert len(ops.sent) == 1
    due = now + 2 + supervisor.DELIVERY_DEADLINE_SECONDS
    sv.step(due - 1, "gen-1")
    assert len(ops.sent) == 1
    sv.step(due, "gen-1")
    assert len(ops.sent) == 2 and "処理量:" not in ops.sent[-1][1]


def test_shortfall_prefers_the_latest_integrated_lane(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes, sup_dir, now = _shortfall_case(tmp_path, monkeypatch)
    lanes_dir = lane_records.record_directory("/tmp/dotfiles/.git", "develop")
    (lanes_dir / "reports" / f"lane-02-{(now - 600) * 1_000_000_000}-integrated.json").write_text("{}", encoding="utf-8")

    data = snapshot.collect(sup_dir, notes, now=now)
    lines = snapshot.shortfall_lines(sup_dir, notes, now=now)

    assert lines[0].endswith("（未達）。直近に統合したレーン: lane-02")
    assert lines[1:] == _attached_timeline(data, "recent_integrated_lanes", "lane-02")
    assert "統合時検証 未記録" in lines[-1], "記録の無い統合時検証を0回にしない"


def test_shortfall_without_any_lane_shows_figures_and_no_target(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1_796_640_000
    notes = _init_notes(tmp_path, now)
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    sup_dir = tmp_path / "state" / "process-loop" / "supervisor"
    sup_dir.mkdir(parents=True)
    (sup_dir / "state.json").write_text(json.dumps({"supervisor_id": "sup-1"}), encoding="utf-8")

    assert snapshot.shortfall_lines(sup_dir, notes, now=now) == [
        "  - 処理量: 3時間の非マージ採用 2件 / 目標60件（未達）。直近3時間に統合したレーンも稼働中のレーンも無い。"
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
    # 案内先のsnapshotも、持ち主を判定できない稼働中のレーンを0本と示さない。  # pyfltr: allow-comment
    text = snapshot.format_text(snapshot.collect(sup_dir, notes, now=now))
    assert "レーン: 0本" not in text.splitlines()
    assert "レーン: 取得不能（スーパーバイザーの状態を読めず、持ち主を判定できない）" in text.splitlines()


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


def test_overdue_periodic_jobs_are_visible_without_pending_items(tmp_path: pathlib.Path) -> None:
    """未達の伝言が0件でも、単独で起こす期限を過ぎた定期の仕事を配送と同じ定義で示す。  pyfltr: allow-comment"""
    interval = periodic.JOBS[0].interval
    origin = 1000.0
    state = {"pending": [], "periodic_origin": origin, "periodic_sent": {"queue": origin + interval}}
    (tmp_path / periodic.FILE).write_text(json.dumps({"alerts": {"at": origin + 600, "session_id": "orch"}}), encoding="utf-8")
    now = origin + interval + 300
    summary = snapshot._supervisor_summary(tmp_path, state, now)  # noqa: SLF001  # pylint: disable=protected-access
    assert summary["oldest_pending_age_seconds"] is None
    assert summary["overdue_periodic"] == [
        {"job": "dotfiles-update", "overdue_seconds": 300, "delivered_unperformed": False},
        {"job": "publication", "overdue_seconds": 300, "delivered_unperformed": False},
        {"job": "report", "overdue_seconds": 300, "delivered_unperformed": False},
    ], "実施を記録した仕事と、届け済みで再通知の間隔内の仕事は含めない"
    assert summary["periodic_in_flight"] == []
    renotify = snapshot._supervisor_summary(tmp_path, state, origin + 2 * interval + 60)  # noqa: SLF001  # pylint: disable=protected-access
    assert {"job": "queue", "overdue_seconds": 60, "delivered_unperformed": True} in renotify["overdue_periodic"], (
        "配送済みで実施の記録が無い仕事は、再通知の期限の超過として届いていない仕事と区別する"
    )

    before = snapshot._supervisor_summary(tmp_path, state, origin + interval - 1)  # noqa: SLF001  # pylint: disable=protected-access
    assert before["overdue_periodic"] == []
    pending = {"dotfiles-update": None, "publication": None, "report": None}
    in_flight = {**state, "wake_attempts": {"w-1": {"periodic": pending}}}
    assert snapshot._supervisor_summary(tmp_path, in_flight, now)["overdue_periodic"] == [], (  # noqa: SLF001  # pylint: disable=protected-access
        "配送の成否を照会中の仕事は数えない"
    )
    flying = snapshot._supervisor_summary(tmp_path, in_flight, now)  # noqa: SLF001  # pylint: disable=protected-access
    assert flying["periodic_in_flight"] == ["dotfiles-update", "publication", "report"], "照会中の仕事は別の欄で示す"
    unread = snapshot._supervisor_summary(tmp_path, None, now)  # noqa: SLF001  # pylint: disable=protected-access
    assert unread["overdue_periodic"] is None, "状態を読めない時は空の配列（超過なし）と区別する"
    assert unread["periodic_in_flight"] is None

    stale = {**state, "wake_attempts": {"w-0": {"periodic": {"alerts": None}}}}
    stale_summary = snapshot._supervisor_summary(tmp_path, stale, now)  # noqa: SLF001  # pylint: disable=protected-access
    assert stale_summary["periodic_in_flight"] == [], "前回の実施より前の回を運ぶ照会は今回の期日の照会中に数えない"
    (tmp_path / periodic.FILE).write_text("{", encoding="utf-8")
    broken = snapshot._supervisor_summary(tmp_path, state, now)  # noqa: SLF001  # pylint: disable=protected-access
    assert broken["overdue_periodic"] is None, "実施の記録が壊れている時は、初回の記録なしと区別して未確認にする"
    assert broken["periodic_in_flight"] is None
    (tmp_path / periodic.FILE).write_text(json.dumps({"alerts": {"at": "昨日"}}), encoding="utf-8")
    invalid = snapshot._supervisor_summary(tmp_path, state, now)  # noqa: SLF001  # pylint: disable=protected-access
    assert invalid["overdue_periodic"] is None, "記録のある仕事の実施時刻が不正な時は、未配送と表示せず未確認にする"
    (tmp_path / periodic.FILE).unlink()
    first = snapshot._supervisor_summary(tmp_path, state, now)  # noqa: SLF001  # pylint: disable=protected-access
    assert first["overdue_periodic"] is not None, "初回で実施の記録が無い時は未確認にせず起動から数える"
    assert {"dotfiles-update", "publication"} <= {item["job"] for item in first["overdue_periodic"]}


def test_queue_reassessment_includes_work_and_temporary_reset_even_at_target(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes, directory, now = _shortfall_case(tmp_path, monkeypatch)
    monkeypatch.setattr(private_notes, "default_private_notes", lambda *_args: notes)
    monkeypatch.setattr(process_loop_status, "TARGET_REGULAR_3H", 1)
    monkeypatch.setattr(loop_judgment, "lane_wis", dict)
    operations = AgentsOperations(directory)
    _write_wi(
        notes / "2026" / "12" / "20261207-100010-001.md",
        frontmatter="target_repo: github.com/ak110/dotfiles\ntype: awi\nstate: processing",
        body="# 処理中",
    )
    _write_wi(
        notes / "2026" / "12" / "20261207-100700-001.md",
        frontmatter="target_repo: github.com/ak110/dotfiles\ntype: uwi\nstate: inbox\nquestion_type: pre_approval",
        body="# 確認\n\n## 質問\n確認\n\n## 回答\nはい\n",
    )
    lines = operations.throughput_shortfall(now)
    assert "回答済みUWI1件（最古20261207-100700-001.md）" in lines[0]
    assert len(lines) == 1
    assert "通常2件（最古20261207-100200-001.md）" in lines[0]
    assert "マージ用1件（最古20261207-100300-001.md）" in lines[0]
    directive = "臨時回復: Codex 13時、08:11残38%、08:37残37%"
    key = loop_judgment.add_directive(directory, "orch-session-2", directive)
    assert directive in AgentsOperations(directory).throughput_shortfall(now)[-1]
    loop_judgment.release_directive(directory, "orch-session-2", key)
    assert operations.throughput_shortfall(now) == lines
    monkeypatch.setattr(private_notes, "default_private_notes", lambda *_args: tmp_path / "missing")
    assert "未取得" in operations.throughput_shortfall(now)[0]


def test_queue_distinguishes_lane_assignment_before_processing(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes, directory, now = _shortfall_case(tmp_path, monkeypatch)
    monkeypatch.setattr(process_loop_status, "TARGET_REGULAR_3H", 1)
    registered = frozenset({"20261207-100200-001.md", "20261207-100300-001.md"})
    monkeypatch.setattr(loop_judgment, "lane_wis", lambda: {"lane": registered})
    (line,) = snapshot.queue_lines(directory, notes, now=now)
    assert "通常1件（最古20261207-100550-001.md）" in line
    assert all(name not in line for name in registered)
    monkeypatch.setattr(loop_judgment, "lane_wis", lambda: None)
    assert "未取得" in snapshot.queue_lines(directory, notes, now=now)[0]


def test_unresolved_wake_is_not_an_overdue_unsent_item(tmp_path):
    state = {
        "pending": [{"id": "a", "queued_at": 0}, {"id": "b", "queued_at": 90}],
        "wake_attempts": {"wake": {"items": ["a"], "session": "dest"}},
    }
    summary = snapshot._supervisor_summary(tmp_path, state, 100)
    assert summary["pending_count"] == 1 and summary["oldest_pending_age_seconds"] == 10
    assert summary["held_wakes"] == [
        {"delivery_id": "wake", "session": "dest", "items": ["a"], "reason": "受理・未配送の確証待ち"}
    ]
    state["wake_attempts"] = {}
    assert not snapshot._supervisor_summary(tmp_path, state, 100)["held_wakes"]
