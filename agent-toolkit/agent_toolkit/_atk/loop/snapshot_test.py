from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
from unittest import mock

import pytest

from agent_toolkit import atk as atk_cli
from agent_toolkit._atk import lane_records, status_resources
from agent_toolkit._atk.loop import cli as loop_cli
from agent_toolkit._atk.loop import judgment as loop_judgment
from agent_toolkit._atk.loop import periodic, publication_scope, snapshot, supervisor_records
from agent_toolkit._atk.serve import entry_index, process_loop_status
from agent_toolkit._atk.wi import frontmatter
from agent_toolkit._testing.process_loop_snapshot_support import (
    configure_repository,
    init_notes,
    setup_supervisor_and_lanes,
    write_wi,
)


def test_collect_and_format_snapshot(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1_796_640_000
    notes = init_notes(tmp_path, now)
    sup_dir = setup_supervisor_and_lanes(tmp_path, now, monkeypatch)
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

    assert data["queue"] is not None and data["queue"]["repositories"] is not None
    (row,) = data["queue"]["repositories"]
    assert row["lanes"] is not None
    assert row["divisions"]["未割当"] == 1 and row["divisions"]["レーンに割り当て済み"] == 2
    assert row["lanes"]["used"] == 3 and row["lanes"]["limit"] == 1
    assert data["queue"]["merge"] == {"ready": 1, "hold": 1, "processing": 0}
    assert data["queue"]["hold"] == 1
    assert data["queue"]["cooldown"] == 1
    assert data["queue"]["unanswered_uwi"] == 1

    assert data["lanes"] is not None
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
    assert data["backlog_non_merge_3h"] == 0, "窓の中で投入した仕事と冷却期限・依存で待つ仕事は積み残しにしない"
    assert data["verdict_non_merge_3h"] == "供給分を処理済み"
    assert "非マージ採用 2件 / 目標60件、積み残し0件（供給分を処理済み）" in text
    assert "- github.com/ak110/dotfiles: 未割当1件、レーンに割り当て済み2件。レーン 使用中3/上限1（" in text
    assert "レーンごとの工程:\n- lane-01 " in text
    assert "未達積残 2件（最古 30分前）" in text
    assert "統合待ち" in text
    assert "統合準備2回" in text
    assert "load1 12.50 / 6コア" in text


@pytest.mark.parametrize("kind", ["context_handoff", "external_wait", "other"])
def test_snapshot_cli_distinguishes_the_latest_blocker(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    now = 1_796_640_000
    sup_dir = setup_supervisor_and_lanes(tmp_path, now, monkeypatch)
    reports = lane_records.record_directory("/tmp/dotfiles/.git", "develop") / "reports"
    handoff = {
        "lane_id": "lane-01",
        "phase": "blocked",
        "head": "a" * 40,
        "summary": "次の担当へ引き継ぐ",
        "blocker": {"kind": kind, "detail": "表示しない詳細"},
    }
    (reports / f"lane-01-{(now - 10) * 1_000_000_000}-blocked.json").write_text(json.dumps(handoff), encoding="utf-8")
    future = {**handoff, "blocker": {"kind": "other", "detail": "未来の報告"}}
    (reports / f"lane-01-{(now + 10) * 1_000_000_000}-blocked.json").write_text(json.dumps(future), encoding="utf-8")
    monkeypatch.setattr(status_resources, "queue_pressure", lambda _now: None)
    monkeypatch.setattr(status_resources, "load_pressure", lambda: None)
    collect = snapshot.collect
    monkeypatch.setattr(snapshot, "collect", lambda: collect(sup_dir, tmp_path / "missing-notes", now=now))

    with pytest.raises(SystemExit) as json_exit:
        atk_cli.main(["wi", "process-loop", "snapshot", "--json"])
    assert json_exit.value.code == 0
    data = json.loads(capsys.readouterr().out)
    lane = data["lanes"][0]
    assert lane["latest_report_phase"] == "blocked"
    assert lane["timeline"]["stages"][-1].get("blocker_kind") == (None if kind == "other" else kind)

    with pytest.raises(SystemExit) as text_exit:
        atk_cli.main(["wi", "process-loop", "snapshot"])
    assert text_exit.value.code == 0
    output = capsys.readouterr().out
    for displayed in ("context_handoff", "external_wait"):
        assert (f"blocked ({displayed})" in output) is (kind == displayed)
    assert "表示しない詳細" not in output


def test_queue_separates_unstarted_ready_from_processing(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """所有の記録がない処理中の項目は再開の区分に数え、未割当には数えない。  pyfltr: allow-comment"""
    now = 1_796_640_000
    notes = init_notes(tmp_path, now)
    sup_dir = setup_supervisor_and_lanes(tmp_path, now, monkeypatch)
    monkeypatch.setattr(status_resources, "queue_pressure", lambda _now: (2, 3, 950.0))
    monkeypatch.setattr(status_resources, "load_pressure", lambda: (12.5, 6))
    before = snapshot.collect(sup_dir, notes, now=now)["queue"]
    write_wi(
        notes / "2026" / "12" / "20261207-130000-001.md",
        frontmatter="target_repo: github.com/ak110/dotfiles\ntype: awi\nstate: processing",
        body="# 処理中の通常AWI",
    )

    after = snapshot.collect(sup_dir, notes, now=now)["queue"]

    assert before is not None and after is not None
    assert before["repositories"] is not None and after["repositories"] is not None
    (old,), (new,) = before["repositories"], after["repositories"]
    assert (new["divisions"]["再開"], new["divisions"]["未割当"]) == (old["divisions"]["再開"] + 1, old["divisions"]["未割当"])


def test_merge_items_of_another_publisher_wait_apart(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """公開担当が別の場所のリポジトリのマージ用AWIは、未割当と滞留に数えず、公開担当の取り込み待ちとして別に示す。

    pyfltr: allow-comment
    """
    now = 1_796_640_000
    notes = init_notes(tmp_path, now)
    sup_dir = setup_supervisor_and_lanes(tmp_path, now, monkeypatch)
    configure_repository(
        tmp_path, monkeypatch, "github.com/ak110/dotfiles", "github.com/example/far", "github.com/example/near"
    )
    monkeypatch.setattr(status_resources, "queue_pressure", lambda _now: (2, 3, 950.0))
    monkeypatch.setattr(status_resources, "load_pressure", lambda: (12.5, 6))
    before = snapshot.collect(sup_dir, notes, now=now)["queue"]
    for name, repo in (
        ("20261207-140000-001.md", "github.com/example/far"),
        ("20261207-140000-002.md", "github.com/example/near"),
    ):
        write_wi(
            notes / "2026" / "12" / name,
            frontmatter=f"target_repo: {repo}\ntype: awi\nstate: inbox\nmerge_branch: feat/x",
            body="# マージ用AWI",
        )
    monkeypatch.setattr(publication_scope, "responsible", lambda repo: repo != "github.com/example/far")
    data = snapshot.collect(sup_dir, notes, now=now)
    after = data["queue"]
    assert before is not None and after is not None
    assert before["unassigned"] is not None and after["unassigned"] is not None
    assert after["unassigned"]["マージ用"]["count"] == before["unassigned"]["マージ用"]["count"] + 1
    assert after["merge_wait_entries"] is not None and "20261207-140000-001.md" not in after["merge_wait_entries"]
    assert "20261207-140000-002.md" in after["merge_wait_entries"]
    assert after["merge_elsewhere"] == {"count": 1, "oldest": "20261207-140000-001.md"}
    assert "公開担当の取り込み待ち: マージ用 1件（最古 20261207-140000-001.md）" in snapshot.format_text(data)


def test_snapshot_lists_only_the_lanes_of_its_own_supervisor(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1_796_640_000
    notes = init_notes(tmp_path, now)
    supervisor = setup_supervisor_and_lanes(tmp_path, now, monkeypatch)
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

    rows = snapshot.collect(supervisor, notes, now=now)["lanes"]
    assert rows is not None
    assert {row["lane"] for row in rows} == {"lane-01", "lane-05"}


def test_missing_merge_file_keeps_adoption_counts(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    now = 1_796_640_000
    notes = init_notes(tmp_path, now)
    (notes / "2026/12/20261207-100100-001.md").unlink()
    # 同時採用の直前までを見る。通常とマージ用が各1件。  pyfltr: allow-comment
    at = now - 1000
    window = snapshot.collect(tmp_path / "missing-sup", notes, now=at)["windows"]["3h"]
    assert (window["adopted_non_merge"], window["adopted_total"]) == (1, 2)
    loop_cli.print_throughput(notes, at)
    assert "直近3時間 1件、直近30分 1件（マージ用AWIを含めると直近3時間 2件）" in capsys.readouterr().out


def test_snapshot_and_status_count_adoptions_with_one_definition(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """同じ採用履歴で、snapshotとstatusの採用件数と目標値が一致する（UWIとマージ用AWIの扱いを含む）。  pyfltr: allow-comment"""
    now = 1_796_640_000
    notes = init_notes(tmp_path, now)
    monkeypatch.setattr(status_resources, "queue_pressure", lambda _now: None)
    monkeypatch.setattr(status_resources, "load_pressure", lambda: None)

    data = snapshot.collect(tmp_path / "missing-sup", notes, now=now)
    loop_cli.print_throughput(notes, now)
    status_text = capsys.readouterr().out

    long, short = data["windows"]["3h"], data["windows"]["30m"]
    goal = process_loop_status.target_text(long["adopted_non_merge"], data["backlog_non_merge_3h"])
    assert (
        f"採用（マージ用AWIを除く）: 直近3時間 {long['adopted_non_merge']}件、直近30分 {short['adopted_non_merge']}件"
        f"（マージ用AWIを含めると直近3時間 {long['adopted_total']}件）、直近3時間の{goal}"
    ) in status_text
    assert long["adopted_total"] != long["adopted_non_merge"], "マージ用AWIの除外が働く履歴で比べる"


def test_recently_integrated_lanes_are_listed_with_timeline(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1_796_640_000
    sup_dir = setup_supervisor_and_lanes(tmp_path, now, monkeypatch)
    monkeypatch.setattr(status_resources, "queue_pressure", lambda _now: None)
    monkeypatch.setattr(status_resources, "load_pressure", lambda: None)
    lanes_dir = lane_records.record_directory("/tmp/dotfiles/.git", "develop")
    (lanes_dir / "reports" / f"lane-02-{(now - 600) * 1_000_000_000}-integrated.json").write_text("{}", encoding="utf-8")
    old = json.loads((lanes_dir / "lane-02.json").read_text(encoding="utf-8"))
    old["lane"] = "lane-05"
    old["integration"] = {"phase": "finalized", "finalization_values": {"completed_at": "2026-12-07T00:00:00+00:00"}}
    (lanes_dir / "lane-05.json").write_text(json.dumps(old), encoding="utf-8")

    data = snapshot.collect(sup_dir, tmp_path / "missing-notes", now=now)

    assert data["lanes"] is not None and data["recent_integrated_lanes"] is not None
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
    sup_dir = setup_supervisor_and_lanes(tmp_path, now, monkeypatch)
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
    sup_dir = setup_supervisor_and_lanes(tmp_path, now, monkeypatch)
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

    assert data["recent_integrated_lanes"] is not None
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
    sup_dir = setup_supervisor_and_lanes(tmp_path, now, monkeypatch)
    monkeypatch.setattr(status_resources, "queue_pressure", lambda _now: None)
    monkeypatch.setattr(status_resources, "load_pressure", lambda: None)
    gone = tmp_path / "state" / "lanes" / "x" / "reports"
    path = sup_dir / "events" / "2.md"
    path.write_text(f"統合完了\n報告: {gone}/lane-09-{(now - 600) * 1_000_000_000}-integrated.json\n", encoding="utf-8")
    os.utime(path, (now - 600, now - 600))

    data = snapshot.collect(sup_dir, tmp_path / "missing-notes", now=now)

    assert data["recent_integrated_lanes"] is not None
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
    notes = init_notes(tmp_path, now)
    sup_dir = setup_supervisor_and_lanes(tmp_path, now, monkeypatch)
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

    assert data["lanes"] is not None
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
    notes = init_notes(tmp_path, now)
    sup_dir = setup_supervisor_and_lanes(tmp_path, now, monkeypatch)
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

    assert data["lanes"] is not None
    lane = next((lane for lane in data["lanes"] if lane["lane"] == "lane-06"), None)
    assert lane is not None and lane["wi_count"] == 1, "統合を終えるまで処理中に数える"
    assert "lane-02" not in [lane["lane"] for lane in data["lanes"]], "全て処置して統合したレーンは数えない"


def test_overdue_periodic_jobs_are_visible_without_pending_items(tmp_path: pathlib.Path) -> None:
    """未達の伝言が0件でも、単独で起こす期限を過ぎた定期の仕事を配送と同じ定義で示す。  pyfltr: allow-comment"""
    interval = periodic.JOBS[0].interval
    standalone = interval + supervisor_records.DELIVERY_DEADLINE_SECONDS
    origin = 1000.0
    state = {"pending": [], "periodic_origin": origin, "periodic_sent": {"queue": origin + interval}}
    (tmp_path / periodic.FILE).write_text(json.dumps({"alerts": {"at": origin + 600, "session_id": "orch"}}), encoding="utf-8")
    now = origin + standalone + 300
    summary = snapshot._supervisor_summary(tmp_path, state, now)  # noqa: SLF001
    assert summary["oldest_pending_age_seconds"] is None
    assert summary["overdue_periodic"] == [
        {"job": "dotfiles-update", "overdue_seconds": 300, "delivered_unperformed": False},
        {"job": "publication", "overdue_seconds": 300, "delivered_unperformed": False},
        {"job": "report", "overdue_seconds": 300, "delivered_unperformed": False},
    ], "実施を記録した仕事と、届け済みで再通知の間隔内の仕事は含めない"
    assert summary["periodic_in_flight"] == []
    renotify = snapshot._supervisor_summary(tmp_path, state, origin + interval + standalone + 60)  # noqa: SLF001
    assert renotify["overdue_periodic"] is not None
    assert {"job": "queue", "overdue_seconds": 60, "delivered_unperformed": True} in renotify["overdue_periodic"], (
        "配送済みで実施の記録が無い仕事は、再通知の期限の超過として届いていない仕事と区別する"
    )

    before = snapshot._supervisor_summary(tmp_path, state, origin + standalone - 1)  # noqa: SLF001
    assert before["overdue_periodic"] == []
    pending = {"dotfiles-update": None, "publication": None, "report": None}
    for advancing in (
        {"periodic_runs": dict.fromkeys(pending, {})},
        {"pending": [{"id": f"periodic-{key}-1", "periodic": key, "queued_at": now} for key in pending]},
    ):
        assert snapshot._supervisor_summary(tmp_path, {**state, **advancing}, now)["overdue_periodic"] == [], (  # noqa: SLF001
            "動いているコマンドと、渡す項目になった結果は遅れに数えない"
        )
    in_flight = {**state, "wake_attempts": {"w-1": {"periodic": pending}}}
    assert snapshot._supervisor_summary(tmp_path, in_flight, now)["overdue_periodic"] == [], (  # noqa: SLF001
        "配送の成否を照会中の仕事は数えない"
    )
    flying = snapshot._supervisor_summary(tmp_path, in_flight, now)  # noqa: SLF001
    assert flying["periodic_in_flight"] == ["dotfiles-update", "publication", "report"], "照会中の仕事は別の欄で示す"
    unread = snapshot._supervisor_summary(tmp_path, None, now)  # noqa: SLF001
    assert unread["overdue_periodic"] is None, "状態を読めない時は空の配列（超過なし）と区別する"
    assert unread["periodic_in_flight"] is None

    stale = {**state, "wake_attempts": {"w-0": {"periodic": {"alerts": None}}}}
    stale_summary = snapshot._supervisor_summary(tmp_path, stale, now)  # noqa: SLF001
    assert stale_summary["periodic_in_flight"] == [], "前回の実施より前の回を運ぶ照会は今回の期日の照会中に数えない"
    (tmp_path / periodic.FILE).write_text("{", encoding="utf-8")
    broken = snapshot._supervisor_summary(tmp_path, state, now)  # noqa: SLF001
    assert broken["overdue_periodic"] is None, "実施の記録が壊れている時は、初回の記録なしと区別して未確認にする"
    assert broken["periodic_in_flight"] is None
    (tmp_path / periodic.FILE).write_text(json.dumps({"alerts": {"at": "昨日"}}), encoding="utf-8")
    invalid = snapshot._supervisor_summary(tmp_path, state, now)  # noqa: SLF001
    assert invalid["overdue_periodic"] is None, "記録のある仕事の実施時刻が不正な時は、未配送と表示せず未確認にする"
    (tmp_path / periodic.FILE).unlink()
    first = snapshot._supervisor_summary(tmp_path, state, now)  # noqa: SLF001
    assert first["overdue_periodic"] is not None, "初回で実施の記録が無い時は未確認にせず起動から数える"
    assert {"dotfiles-update", "publication"} <= {item["job"] for item in first["overdue_periodic"]}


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


def test_scan_reads_the_shared_analysis_without_writing_it(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`cache_path`を渡さなくても、`atk wi list`などが保存した解析結果を読み、照会では書かない。  pyfltr: allow-comment"""
    cache = tmp_path / "state" / "wi-entry-index.json"
    monkeypatch.setattr(entry_index, "default_cache_path", lambda: cache)
    path = tmp_path / "2026" / "12" / "20261207-100000-001.md"
    write_wi(path, frontmatter="type: awi\nstate: inbox", body="first")
    os.utime(path, (1_796_640_000, 1_796_640_000))
    with mock.patch.object(frontmatter, "parse_frontmatter", wraps=frontmatter.parse_frontmatter) as parser:
        first = snapshot.scan_entries(tmp_path)
        assert first is not None and parser.call_count == 1 and not cache.exists()
        entry_index.EntryIndex(tmp_path, cache_path=cache).scan(("inbox",))
        saved = cache.read_bytes()
        parser.reset_mock()
        again = snapshot.scan_entries(tmp_path)
        assert again is not None and parser.call_count == 0
        write_wi(path.with_name("20261207-100001-001.md"), frontmatter="type: awi\nstate: inbox", body="new")
        added = snapshot.scan_entries(tmp_path)
        assert added is not None and len(added) == 2 and parser.call_count == 1
    assert again[0].text == first[0].text and cache.read_bytes() == saved


def test_restart_reuses_only_intact_wi_analysis(tmp_path: pathlib.Path) -> None:
    cache = tmp_path / "wi-entry-index.json"
    path = tmp_path / "2026" / "12" / "20261207-100000-001.md"
    write_wi(path, frontmatter="type: awi\nstate: inbox", body="first")
    os.utime(path, (1_796_640_000, 1_796_640_000))

    def scan(expected_calls: int) -> str:
        with mock.patch.object(frontmatter, "parse_frontmatter", wraps=frontmatter.parse_frontmatter) as parser:
            entries = snapshot.scan_entries(tmp_path, cache_path=cache)
            assert entries is not None and len(entries) == 1
            assert parser.call_count == expected_calls
            return entries[0].text

    original = scan(1)
    assert scan(0) == original
    path.write_text(original.replace("first", "other"), encoding="utf-8")
    os.utime(path, (1_796_640_000, 1_796_640_000))
    assert "other" in scan(1)
    payload = json.loads(cache.read_text(encoding="utf-8"))
    payload["version"] = -1
    cache.write_text(json.dumps(payload), encoding="utf-8")
    scan(1)
    payload = json.loads(cache.read_text(encoding="utf-8"))
    next(iter(payload["entries"].values()))[2]["state"] = "adopted"
    cache.write_text(json.dumps(payload), encoding="utf-8")
    scan(1)
    cache.write_text("{", encoding="utf-8")
    scan(1)
    cache.unlink()
    scan(1)
    path.write_text("---\ntype: awi", encoding="utf-8")
    os.utime(path, (1_796_640_000, 1_796_640_000))
    scan(1)
    scan(1)
    path.unlink()
    assert snapshot.scan_entries(tmp_path, cache_path=cache) == []
