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
from agent_toolkit._atk.loop import publication_scope, runner, supervisor_inbox, supervisor_lines, supervisor_records
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps, _ids, _started
from agent_toolkit._common import display_time, session_registry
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
    tmp_path: pathlib.Path, cutoff_hour: int, slot_hour: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """スーパーバイザーは締切の直前に起こさず、締切の直後に便の締切を送る。  pyfltr: allow-comment"""
    monkeypatch.setattr(publication_scope, "release_due_here", lambda: False)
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
    assert not ops.sent, "担当する巡回先がなければ締切の後も起こさない"
    monkeypatch.setattr(publication_scope, "release_due_here", lambda: True)
    supervisor.step(cutoff + 2, "gen-1")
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


def _report(tmp_path: pathlib.Path, name: str, summary: str = "計画") -> pathlib.Path:
    path = tmp_path / "lanes" / lane_report.REPORTS / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"lane_id": "lane-01", "summary": summary}, ensure_ascii=False), encoding="utf-8")
    return path


def test_short_bodies_and_the_reports_they_point_to_ride_the_wake(tmp_path: pathlib.Path) -> None:
    """担当の本文と報告は伝言だけで読め、伝言の項目の行と見分けられる。大きいものは所在だけを示す。  pyfltr: allow-comment"""
    ops = FakeOps(tmp_path)
    supervisor, orchestrator = _started(tmp_path, ops)
    small, large = _report(tmp_path, "small", "短い報告"), _report(tmp_path, "large", "長い報告" * 2000)
    wrapped = '<atk-auto source="agents-notify" kind="delivery" from="delegate:x">\n- 担当の箇条書き\n報告: {}\n</atk-auto>'
    ops.notice("worker-a", text=wrapped.format(small))
    ops.end("worker-b", text=f"統合準備完了\n報告: {large}")
    ops.end("worker-c", text="長い本文" * 2000)
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    text = ops.sent[0][1]
    assert _ids(text) == ["notice-1", "end-2", "end-3"]
    assert "    - 担当の箇条書き" in text and "atk-auto" not in text
    assert "短い報告" in text
    assert str(large) in text and "長い報告" not in text, "上限を超える報告は所在だけを示す"
    assert "長い本文" not in text and "本文 " in text[text.index("worker-c") :]
    assert all(line.startswith(("[", "- [", "  ")) for line in text.splitlines()), "担当の本文を項目の行と取り違えない"


def test_an_end_that_only_repeats_a_delivered_report_waits_for_the_next_wake(tmp_path: pathlib.Path) -> None:
    ops = FakeOps(tmp_path)
    supervisor, orchestrator = _started(tmp_path, ops)
    report = _report(tmp_path, "ready")
    ops.notice("worker-a", text=f"レーンの報告: lane-01 integration_ready\n報告: {report}")
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    ops.status[orchestrator] = "completed"
    ops.end("worker-a", text=f"\n統合準備完了\n報告: {report}\n", next_action="応答待ち")
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    supervisor.step(NOW + 20, "gen-1")
    assert len(ops.sent) == 1, "報告済みの内容だけでは起こさない"
    ops.end("worker-b")
    supervisor.step(NOW + 30, "gen-1")
    assert _ids(ops.sent[1][1]) == ["end-3", "end-2"], "終了は失わず、次の伝言に添える"
    repeated = ops.sent[1][1][ops.sent[1][1].index("[end-2]") :]
    assert "新しい事項は無い" in repeated and "応答待ち" in repeated and "本文の全文" not in repeated
    assert not supervisor.state.pending


def test_a_repeated_end_wakes_alone_at_the_delivery_deadline(tmp_path: pathlib.Path) -> None:
    ops = FakeOps(tmp_path)
    supervisor, orchestrator = _started(tmp_path, ops)
    report = _report(tmp_path, "ready")
    ops.notice("worker-a", text=f"報告: {report}")
    ops.end("worker-a", text=f"統合完了\n報告: {report}")
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    assert _ids(ops.sent[0][1]) == ["notice-1", "end-2"], "通知と一緒に溜まった終了は同じ伝言で渡す"
    ops.status[orchestrator] = "completed"
    ops.end("worker-a", text=f"統合完了\n報告: {report}")
    supervisor.step(NOW + 20, "gen-1")
    supervisor.step(NOW + 20 + sv.DELIVERY_DEADLINE_SECONDS - 1, "gen-1")
    assert len(ops.sent) == 1
    supervisor.step(NOW + 20 + sv.DELIVERY_DEADLINE_SECONDS, "gen-1")
    assert [_ids(text) for _, text in ops.sent[1:]] == [["end-3"]]


@pytest.mark.parametrize(
    ("status", "text"),
    [
        ("completed", "統合準備完了\n報告: {new}"),
        ("completed", "統合準備完了\n判断が要る: 基点が古い\n報告: {known}"),
        ("completed", "判断が要る: 基点が古いので取り込み直してよいか\n報告: {known}"),
        ("completed", "気付いた改善点: 遅い\n報告: {known}"),
        ("completed", "統合準備完了"),
        ("failed", "統合準備完了\n報告: {known}"),
    ],
)
def test_ends_with_something_new_carry_their_whole_body(tmp_path: pathlib.Path, status: str, text: str) -> None:
    ops = FakeOps(tmp_path)
    supervisor, orchestrator = _started(tmp_path, ops)
    known, new = _report(tmp_path, "known"), _report(tmp_path, "new")
    ops.notice("worker-a", text=f"報告: {known}")
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    ops.status[orchestrator] = "completed"
    ops.end("worker-a", status=status, text=text.format(known=known, new=new))
    supervisor.step(NOW + 20, "gen-1")
    supervisor.step(NOW + 20 + sv.DELIVERY_DEADLINE_SECONDS, "gen-1")
    assert [_ids(sent) for _, sent in ops.sent[1:]] == [["end-2"]]
    assert all(line in ops.sent[1][1] for line in text.format(known=known, new=new).splitlines()), "本文の全文を載せる"


def test_every_phase_heading_with_a_known_report_is_a_repeated_end(tmp_path: pathlib.Path) -> None:
    for number, heading in enumerate(sorted(supervisor_inbox.PHASE_HEADINGS)):
        ops = FakeOps(tmp_path / str(number))
        supervisor, orchestrator = _started(tmp_path / str(number), ops)
        report = _report(tmp_path, "known")
        ops.notice("worker-a", text=f"報告: {report}")
        ops.status[orchestrator] = "completed"
        supervisor.step(NOW + 10, "gen-1")
        ops.status[orchestrator] = "completed"
        ops.end("worker-a", text=f"{heading}\n報告: {report}")
        supervisor.step(NOW + 20, "gen-1")
        assert len(ops.sent) == 1, heading


def test_one_wake_quotes_the_same_report_once(tmp_path: pathlib.Path) -> None:
    ops = FakeOps(tmp_path)
    supervisor, orchestrator = _started(tmp_path, ops)
    shared, own = _report(tmp_path, "shared", "共有の報告"), _report(tmp_path, "own", "同じ回収の報告")
    ops.notice("worker-a", text=f"報告: {shared}")
    ops.end("worker-a", text=f"実装完了\n報告: {shared}")
    for session, body, notice in (
        ("worker-b", f"統合準備完了\n報告: {own}", f"レーンの報告\n報告: {own}"),
        ("worker-c", "終わった", "長い通知" * 2000),
    ):
        ops.end(session, text=body)
        path = tmp_path / f"{session}-notices.md"
        path.write_text(notice, encoding="utf-8")
        ops.entries[-1]["row"]["notice_path"] = str(path)
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    text = ops.sent[0][1]
    assert text.count("共有の報告") == 1 and text.count("同じ回収の報告") == 1
    short, long = text[text.index("worker-b") : text.index("worker-c")], text[text.index("worker-c") :]
    assert "通知の全文" in short and "通知のファイルも読み" not in short, "全文を添えた通知は開かせない"
    assert "通知の全文" not in long and "通知のファイルも読み" in long


@pytest.mark.parametrize("key", ["queue", "merge_wait", "publication", "operations"])
def test_large_command_outputs_explain_why_to_read_the_file(tmp_path: pathlib.Path, key: str) -> None:
    body = tmp_path / "body.md"
    counts: dict[str, int] = {
        "処理量": 4,
        "未達": 1,
        "積み残し": 20,
        "要対応": 2,
        "観測期限": 1,
        "未割当通常": 5,
        "未割当マージ用": 2,
    }
    previous: dict[str, int | None] = dict.fromkeys(counts, 3)
    capacity = {"使用中": 4, "上限": 6, "未割当": 40}
    item: supervisor_records.PendingItem = {
        "id": "test",
        "body": str(body),
        "queue_counts": {**counts, **capacity},
        "previous": previous,
    }
    if key == "merge_wait":
        item["merge_wait"] = True
    else:
        item["periodic"] = key
    text = "x" * supervisor_lines.INLINE_LIMIT_BYTES
    body.write_text(text, encoding="utf-8")
    small = supervisor_lines.item_line(item)
    assert text in small and "要約" not in small
    body.write_text(text + "x", encoding="utf-8")
    large = supervisor_lines.item_line(item)
    if key == "queue":
        assert "使用中4、上限6、未割当40" in small and large.count("使用中4、上限6、未割当40") == 2
    assert text not in large and str(body) in large and "全文を読む" in large
    if key in {"queue", "merge_wait"}:
        for label, value in counts.items():
            if label != "未達":
                assert f"{label}{value}件（{value - 3:+d}）" in large
        assert "未達、改善の処置を判断" in large
        assert "要対応・観測期限超過は前回と同数でも全文から項目ごとに処置する。" in large
        unchanged_overdue: supervisor_records.PendingItem = {
            **item,
            "queue_counts": {**counts, **capacity, "未達": 0, "要対応": 9, "観測期限": 9},
            "previous": {**previous, "要対応": 9, "観測期限": 9},
        }
        unchanged_line = supervisor_lines.item_line(unchanged_overdue)
        assert "観測期限9件（+0）" in unchanged_line
        assert "3時間の処理量は未達なし。要対応・観測期限超過は前回と同数でも全文から項目ごとに処置する。" in unchanged_line
        clean_counts: supervisor_records.PendingItem = {
            **item,
            "queue_counts": {**counts, **capacity, "未達": 0, "要対応": 0, "観測期限": 0},
        }
        assert "要対応・観測期限超過は前回と同数でも" not in supervisor_lines.item_line(clean_counts)
    else:
        assert "要約（冒頭）" in large


@pytest.mark.parametrize("size", [1, 5000])
def test_queue_retains_the_last_success_even_without_delivery(tmp_path: pathlib.Path, size: int) -> None:
    ops = FakeOps(tmp_path)
    supervisor, _ = _started(tmp_path, ops)

    def finish(offset: int, actual: int | None, *, deliver: bool = True) -> str:
        st = supervisor.state
        st.periodic_runs["queue"] = {"id": f"q-{offset}", "at": NOW + offset}
        counts = {"処理量": actual, "観測時刻": int(NOW + offset + 3)}
        result = supervisor_records.CommandResult(deliver, "x" * size, queue_counts=counts)
        supervisor._finish_command("queue", result)  # noqa: SLF001
        return supervisor_lines.item_line(st.pending.pop()) if deliver else ""

    first = finish(0, None)
    assert "今回未確認" in first and "前回値なし" in first
    finish(30, 0, deliver=False)
    supervisor = sv.Supervisor(supervisor.directory, ops)
    for offset in (60, 90):
        failed = finish(offset, None)
        assert "今回未確認" in failed and "前回成功0件" in failed
        assert display_time.format_display_time(NOW + 33, seconds=True) in failed
    recovered = finish(120, 7)
    assert "今回7件" in recovered and "前回成功" not in recovered
    assert "前回成功7件" in finish(150, None)


def test_queue_baseline_changes_only_on_delivery(tmp_path: pathlib.Path) -> None:
    ops = FakeOps(tmp_path)
    supervisor, orchestrator = _started(tmp_path, ops)
    st = supervisor.state
    st.delivered_queue["queue"] = {"未割当通常": 5}
    st.periodic_runs["queue"] = {"id": "q", "at": NOW}
    result = supervisor_records.CommandResult(True, "長い" * 2000, queue_counts={"未割当通常": 3})
    supervisor._finish_command("queue", result)  # noqa: SLF001
    item = st.pending[-1]
    item["queued_at"] = NOW
    assert st.delivered_queue["queue"] == {"未割当通常": 5}
    assert "未割当通常3件（-2）" in supervisor_lines.item_line(item)
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + sv.DELIVERY_DEADLINE_SECONDS + 1, "gen-1")
    assert st.delivered_queue["queue"] == {"未割当通常": 3}
