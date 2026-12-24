"""スーパーバイザーが1時間ごとに監査役を独立した会話で起動し、返却を受けて破棄する振る舞い。  pyfltr: allow-comment

外部（agents_server）は`supervisor_test`の偽物の操作で置き換える。
"""

from __future__ import annotations

import datetime
import pathlib
import re
import typing

import pytest

from agent_toolkit._atk import launch_admission_port, payg_launch
from agent_toolkit._atk.loop import periodic, supervisor_audit, supervisor_records
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps
from agent_toolkit._common import claude_quota_guard, usage_forecast


@pytest.fixture(name="ops")
def _ops(tmp_path: pathlib.Path) -> FakeOps:
    return FakeOps(tmp_path)


def _started(tmp_path: pathlib.Path, ops: FakeOps) -> tuple[sv.Supervisor, str]:
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    supervisor.step(NOW, "gen-1")
    orchestrator = supervisor.state.orchestrator
    assert orchestrator is not None
    return supervisor, orchestrator


def _audits(ops: FakeOps) -> list[str]:
    return [key for key in ops.launches if key.startswith("audit:")]


def _audit_end(ops: FakeOps, session: str, body: str, status: str = "completed") -> None:
    ops.end(session, status)
    pathlib.Path(ops.entries[-1]["row"]["agent_message_path"]).write_text(body, encoding="utf-8")


def test_audit_starts_hourly_only_after_orchestrator_turns(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    supervisor.step(NOW + supervisor_records.AUDIT_INTERVAL_SECONDS - 1, "gen-1")
    assert not _audits(ops), "間隔の前は起動しない"

    supervisor.step(NOW + supervisor_records.AUDIT_INTERVAL_SECONDS, "gen-1")
    assert _audits(ops) == ["audit:0"], "起動の後のturnがあれば間隔で起動する"
    auditor = supervisor.state.audit_session
    assert auditor is not None and auditor != orchestrator
    arguments = supervisor._audit_arguments()  # noqa: SLF001
    assert arguments["mode"] == "task" and arguments["subagent_md_path"] == supervisor_records.AUDIT_ROLE
    assert arguments["extra_params"]["前回の監査結果"] == "なし"

    _audit_end(ops, auditor, "状態: completed\n" + supervisor_records.AUDIT_NOTHING + "\n")
    supervisor.step(NOW + supervisor_records.AUDIT_INTERVAL_SECONDS + 60, "gen-1")
    assert auditor in ops.stopped, "turnが終わった監査役の会話は破棄する"
    assert supervisor.state.audit_session is None

    # 定期の仕事が単独で起こす期限を過ぎていると監査するため、実施を記録して期限前にする。  # pyfltr: allow-comment
    periodic.record(
        tmp_path / "supervisor", orchestrator, list(periodic.KEYS), at=NOW + 2 * supervisor_records.AUDIT_INTERVAL_SECONDS
    )
    supervisor.step(NOW + 2 * supervisor_records.AUDIT_INTERVAL_SECONDS + 1, "gen-1")
    assert _audits(ops) == ["audit:0"], "前回の監査からオーケストレーターを起こしていなければ省く"

    ops.status[orchestrator] = "completed"
    ops.end("worker-a")
    supervisor.step(NOW + 2 * supervisor_records.AUDIT_INTERVAL_SECONDS + 2, "gen-1")
    supervisor.step(NOW + 2 * supervisor_records.AUDIT_INTERVAL_SECONDS + 3, "gen-1")
    assert _audits(ops) == ["audit:0", "audit:1"], "起こした後は次の点検で起動する"
    arguments = supervisor._audit_arguments()  # noqa: SLF001
    assert arguments["extra_params"]["前回の監査結果"].endswith("audit/last.md")


def test_audit_starts_while_wakes_keep_failing_to_reach_the_orchestrator(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    supervisor.step(NOW + supervisor_records.AUDIT_INTERVAL_SECONDS, "gen-1")
    auditor = supervisor.state.audit_session
    assert auditor is not None
    _audit_end(ops, auditor, "状態: completed\n" + supervisor_records.AUDIT_NOTHING + "\n")
    supervisor.step(NOW + supervisor_records.AUDIT_INTERVAL_SECONDS + 60, "gen-1")
    assert supervisor.state.audit_session is None

    ops.status[orchestrator] = "completed"
    ops.end("worker-a")
    ops.replies = ["timed_out"] * 100
    supervisor.step(NOW + supervisor_records.AUDIT_INTERVAL_SECONDS + 120, "gen-1")
    assert not ops.sent[1:], "起こしは届いていない"
    assert any(not item.get("quiet") for item in supervisor.state.pending), "届けるべき項目が残る"
    supervisor.step(NOW + 2 * supervisor_records.AUDIT_INTERVAL_SECONDS + 1, "gen-1")
    assert _audits(ops) == ["audit:0", "audit:1"], "起こしが届かないまま項目が残れば、起こしが無くても起動する"


def test_only_one_audit_runs_and_a_stuck_one_is_discarded(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    start = NOW + supervisor_records.AUDIT_INTERVAL_SECONDS
    ops.status[orchestrator] = "completed"
    ops.end("worker-a")
    supervisor.step(start, "gen-1")
    auditor = supervisor.state.audit_session
    assert auditor is not None
    for offset in (1, supervisor_records.AUDIT_INTERVAL_SECONDS // 2, supervisor_records.AUDIT_TIMEOUT_SECONDS - 1):
        ops.status[orchestrator] = "completed"
        ops.end("worker-b")
        supervisor.step(start + offset, "gen-1")
    assert _audits(ops) == ["audit:0"], "実行中は2つ目を起動しない"
    assert auditor not in ops.stopped

    supervisor.step(start + supervisor_records.AUDIT_TIMEOUT_SECONDS, "gen-1")
    assert auditor in ops.stopped, "終わらない監査役は打ち切る"
    supervisor.step(start + supervisor_records.AUDIT_TIMEOUT_SECONDS + 1, "gen-1")
    assert _audits(ops) == ["audit:0", "audit:1"], "打ち切りの後は次の間隔で起動し直す"


def test_audit_findings_reach_the_orchestrator_and_the_next_audit(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    supervisor.step(NOW + supervisor_records.AUDIT_INTERVAL_SECONDS, "gen-1")
    auditor = supervisor.state.audit_session
    assert auditor is not None
    report = "状態: completed\nオーケストレーターへの伝言:\n- 統合レーンを2件ずつに分けた\n"
    _audit_end(ops, auditor, report)
    ops.status[orchestrator] = "completed"
    received = NOW + supervisor_records.AUDIT_INTERVAL_SECONDS + 30
    supervisor.step(received, "gen-1")
    supervisor.step(received + supervisor_records.DELIVERY_DEADLINE_SECONDS - 1, "gen-1")
    assert not any("監査役" in text for _, text in ops.sent), "重要の印がない伝言は期限まで単独で起こさない"
    supervisor.step(received + supervisor_records.DELIVERY_DEADLINE_SECONDS, "gen-1")
    # 監査の間隔では定期の仕事も期限を過ぎているため、実行中の会話へ先に定期の伝言が届く。  # pyfltr: allow-comment
    audited = [text for _, text in ops.sent if "監査役" in text]
    assert len(audited) == 1
    assert auditor not in audited[0], "監査役のturn終了を担当の終了として送らない"
    assert re.search(r"^- \[audit-\d+\] ", audited[0], re.M), "画面が監査の項目を見分ける見出し"
    assert "統合レーンを2件ずつに分けた" in audited[0], "結果はオーケストレーターの会話に残す"
    last = tmp_path / "supervisor" / supervisor_records.AUDIT_DIRECTORY / supervisor_records.AUDIT_LAST
    assert last.read_text(encoding="utf-8") == report, "次の監査役へ直近の返却だけを残す"


def test_a_failed_audit_launch_waits_for_the_next_interval(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.launch_results["audit:0"] = "failed"
    ops.status[orchestrator] = "completed"
    ops.end("worker-a")
    supervisor.step(NOW + supervisor_records.AUDIT_INTERVAL_SECONDS, "gen-1")
    assert supervisor.state.audit_session is None
    ops.status[orchestrator] = "completed"
    ops.end("worker-b")
    supervisor.step(NOW + supervisor_records.AUDIT_INTERVAL_SECONDS + 60, "gen-1")
    assert _audits(ops) == ["audit:0"], "失敗の直後に起動し直さない"
    assert supervisor.state.orchestrator == orchestrator, "監査役の失敗でオーケストレーターを交代させない"
    ops.status[orchestrator] = "completed"
    ops.end("worker-c")
    supervisor.step(NOW + 2 * supervisor_records.AUDIT_INTERVAL_SECONDS, "gen-1")
    assert _audits(ops) == ["audit:0", "audit:1"]


def test_audit_state_survives_a_supervisor_restart(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, _ = _started(tmp_path, ops)
    supervisor.step(NOW + supervisor_records.AUDIT_INTERVAL_SECONDS, "gen-1")
    auditor = supervisor.state.audit_session
    restarted = sv.Supervisor(tmp_path / "supervisor", ops)
    assert restarted.state.audit_session == auditor
    restarted.step(NOW + supervisor_records.AUDIT_INTERVAL_SECONDS + 30, "gen-1")
    assert _audits(ops) == ["audit:0"], "起動し直したスーパーバイザーも実行中の監査役を重ねない"


def test_an_audit_without_messages_rides_on_the_next_wake(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    supervisor.step(NOW + supervisor_records.AUDIT_INTERVAL_SECONDS, "gen-1")
    auditor = supervisor.state.audit_session
    assert auditor is not None
    _audit_end(ops, auditor, "状態: completed\n" + supervisor_records.AUDIT_NOTHING + "\n数えた値: レーン0\n")
    periodic.record(
        tmp_path / "supervisor", orchestrator, list(periodic.KEYS), at=NOW + supervisor_records.AUDIT_INTERVAL_SECONDS
    )
    ops.status[orchestrator] = "completed"
    sent = len(ops.sent)
    supervisor.step(NOW + supervisor_records.AUDIT_INTERVAL_SECONDS + 30, "gen-1")
    assert len(ops.sent) == sent, "伝言の無い結果だけでは起こさない"
    ops.end("worker-a")
    supervisor.step(NOW + supervisor_records.AUDIT_INTERVAL_SECONDS + 60, "gen-1")
    assert len(ops.sent) == sent + 1
    assert "worker-a" in ops.sent[-1][1]
    assert "数えた値: レーン0" in ops.sent[-1][1], "次の起こしに添えて会話の記録に残す"
    assert ops.sent[-1][1].index("worker-a") < ops.sent[-1][1].index("[audit-"), "監査の項目は伝言の末尾に置く"


def test_a_late_auditor_from_an_abandoned_launch_is_discarded(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.launch_results["audit:0"] = "unknown"
    supervisor.step(NOW + supervisor_records.AUDIT_INTERVAL_SECONDS, "gen-1")
    assert supervisor.state.audit_session is None
    del ops.launch_results["audit:0"]
    supervisor.step(NOW + supervisor_records.AUDIT_INTERVAL_SECONDS + 30, "gen-1")
    late = ops.launch_results["audit:0"]
    assert late in ops.stopped, "見限った起動から現れた監査役は破棄する"
    ops.status[orchestrator] = "completed"
    ops.end(late)
    ops.end("worker-a")
    supervisor.step(NOW + supervisor_records.AUDIT_INTERVAL_SECONDS + 60, "gen-1")
    assert ops.sent and late not in ops.sent[-1][1], "破棄した監査役の終了を担当の終了として送らない"
    assert "worker-a" in ops.sent[-1][1]


def test_an_abandoned_launch_refused_while_full_is_not_requested_again(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    """満員なら見限った起動は存在しない。照会し続けると、空いた時に監査役を始めて破棄することになる。  pyfltr: allow-comment"""
    supervisor, _orchestrator = _started(tmp_path, ops)
    ops.launch_results["audit:0"] = "unknown"
    supervisor.step(NOW + supervisor_records.AUDIT_INTERVAL_SECONDS, "gen-1")
    assert "audit:0" in supervisor.state.audit_abandoned
    ops.launch_results["audit:0"] = "full"
    supervisor.step(NOW + supervisor_records.AUDIT_INTERVAL_SECONDS + 30, "gen-1")
    assert "audit:0" not in supervisor.state.audit_abandoned


def test_an_auditor_starting_after_a_long_queue_audits_with_the_full_time_limit(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, _orchestrator = _started(tmp_path, ops)
    ops.launch_results["audit:0"] = "pending"
    requested = NOW + supervisor_records.AUDIT_INTERVAL_SECONDS
    waited = 3 * supervisor_records.LAUNCH_TIMEOUT_SECONDS
    for offset in range(0, waited, 300):
        supervisor.step(requested + offset, "gen-1")
    assert not supervisor.state.audit_failure_count and not supervisor.state.audit_abandoned

    del ops.launch_results["audit:0"]
    supervisor.step(requested + waited, "gen-1")
    auditor = supervisor.state.audit_session
    assert auditor is not None and set(_audits(ops)) == {"audit:0"}
    supervisor.step(requested + waited + supervisor_records.AUDIT_TIMEOUT_SECONDS - 1, "gen-1")
    assert auditor not in ops.stopped, "空きを待った時間を監査役の作業の上限に含めない"


def test_only_the_nothing_line_itself_makes_an_audit_quiet(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    supervisor.step(NOW + supervisor_records.AUDIT_INTERVAL_SECONDS, "gen-1")
    auditor = supervisor.state.audit_session
    assert auditor is not None
    nothing = supervisor_records.AUDIT_NOTHING
    quoted = f"状態: completed\nオーケストレーターへの伝言:\n- 項目A\n前回の指摘の処置: 前回は「{nothing}」\n"
    _audit_end(ops, auditor, quoted)
    periodic.record(
        tmp_path / "supervisor", orchestrator, list(periodic.KEYS), at=NOW + supervisor_records.AUDIT_INTERVAL_SECONDS
    )
    ops.status[orchestrator] = "completed"
    sent = len(ops.sent)
    received = NOW + supervisor_records.AUDIT_INTERVAL_SECONDS + 30
    supervisor.step(received, "gen-1")
    supervisor.step(received + supervisor_records.DELIVERY_DEADLINE_SECONDS, "gen-1")
    assert len(ops.sent) == sent + 1, "伝言を引用しただけの返却は伝言ありとして起こす"
    assert supervisor_records.AUDIT_LINE_FINDINGS in ops.sent[-1][1]


def test_audit_waits_while_the_orchestrator_waits_for_the_usage_limit(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    """2026-12-10、5時間枠の解除待ちの間に監査役を4回起動し、全て同じ上限で失敗した。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    interval = supervisor_records.AUDIT_INTERVAL_SECONDS
    resets = NOW + interval + 600
    error = {
        "type": "usage_limit",
        "limit_type": "five_hour",
        "resets_at": datetime.datetime.fromtimestamp(resets, datetime.UTC).isoformat(),
    }
    waiting = supervisor_records.quota({"status": "running", "engine": "claude", "api_error": error})
    assert waiting is not None
    ops.quota[orchestrator] = waiting
    for at in (NOW + interval, resets - 1):
        supervisor.step(at, "gen-1")
    assert not _audits(ops), "解除待ちの間は間隔を過ぎても起動しない"
    assert supervisor.state.orchestrator == orchestrator

    del ops.quota[orchestrator]
    supervisor.step(resets + 60, "gen-1")
    assert _audits(ops) == ["audit:0"], "解除待ちが終わった最初の点検で起動する"


def test_audit_starts_while_only_due_periodic_jobs_keep_failing_to_arrive(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    """伝言の積残が0件でも、定期の仕事が単独で起こす期限を過ぎたまま届かなければ、次の監査の間隔で起動する。

    定期の仕事を記録済みで期限前なら、従来どおり起こしていない間は監査を省く。  pyfltr: allow-comment
    """
    supervisor, orchestrator = _started(tmp_path, ops)
    supervisor.state.periodic_origin = NOW - 24 * 3600
    ops.replies = ["refused"] * 1000
    supervisor.step(NOW + supervisor_records.AUDIT_INTERVAL_SECONDS, "gen-1")
    auditor = supervisor.state.audit_session
    assert auditor is not None
    _audit_end(ops, auditor, "状態: completed\n" + supervisor_records.AUDIT_NOTHING + "\n")
    supervisor.step(NOW + supervisor_records.AUDIT_INTERVAL_SECONDS + 60, "gen-1")
    assert not ops.sent and supervisor.state.orchestrator == orchestrator
    assert all(item.get("quiet") for item in supervisor.state.pending), "届けるべき伝言の積残は無い"
    supervisor.step(NOW + 2 * supervisor_records.AUDIT_INTERVAL_SECONDS + 1, "gen-1")
    assert _audits(ops) == ["audit:0", "audit:1"], "定期の起こしが届かないまま期限を過ぎていれば監査する"


def test_audit_is_skipped_when_periodic_jobs_are_recorded_and_nothing_was_woken(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    periodic.record(
        tmp_path / "supervisor", orchestrator, list(periodic.KEYS), at=NOW + supervisor_records.AUDIT_INTERVAL_SECONDS
    )
    supervisor.step(NOW + supervisor_records.AUDIT_INTERVAL_SECONDS, "gen-1")
    auditor = supervisor.state.audit_session
    assert auditor is not None
    _audit_end(ops, auditor, "状態: completed\n" + supervisor_records.AUDIT_NOTHING + "\n")
    supervisor.step(NOW + supervisor_records.AUDIT_INTERVAL_SECONDS + 60, "gen-1")
    sent = len(ops.sent)
    later = NOW + 2 * supervisor_records.AUDIT_INTERVAL_SECONDS + 1
    periodic.record(tmp_path / "supervisor", orchestrator, list(periodic.KEYS), at=later - 60)
    supervisor.step(later, "gen-1")
    assert len(ops.sent) == sent and _audits(ops) == ["audit:0"], "定期が期限前で起こしも無ければ省く"


def _claude_rejected(supervisor: sv.Supervisor, payg: bool, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Claudeをサブスクリプションの週次上限で外した状態にし、従量課金の可否の照会を記録する。  pyfltr: allow-comment"""
    supervisor.state.rejected_engines["claude"] = NOW + 4 * 86400
    calls: list[tuple[str, str]] = []

    def available(engine: str, model_type: str) -> bool:
        calls.append((engine, model_type))
        return payg

    monkeypatch.setattr(payg_launch, "available", available)
    return calls


@pytest.mark.parametrize(
    ("payg", "rejected_payg", "expected"),
    [(True, False, ["claude"]), (True, True, None), (False, False, None)],
    ids=["payg-usable", "payg-rejected", "no-budget"],
)
def test_audit_tries_payg_only_where_the_orchestrator_would(
    tmp_path: pathlib.Path,
    ops: FakeOps,
    monkeypatch: pytest.MonkeyPatch,
    payg: bool,
    rejected_payg: bool,
    expected: list[str] | None,
) -> None:
    """2026-12-11、Claudeの週次枠が尽きた間、従量課金で動くオーケストレーターの監査役だけが毎回上限で失敗した。

    pyfltr: allow-comment
    """
    supervisor, _orchestrator = _started(tmp_path, ops)
    calls = _claude_rejected(supervisor, payg, monkeypatch)
    if rejected_payg:
        supervisor.state.rejected_payg["claude"] = NOW + 4 * 86400
    supervisor.step(NOW + supervisor_records.AUDIT_INTERVAL_SECONDS, "gen-1")
    assert _audits(ops) == ["audit:0"] and supervisor.state.audit_session is not None
    arguments = ops.arguments[ops.launches.index("audit:0")]
    assert arguments.get("payg_only_engines") == expected
    assert "excluded_engines" not in arguments, "サブスクリプションの候補の扱いは受付の判定に任せる"
    assert all(model_type == supervisor_audit.AUDIT_MODEL_TYPE for _engine, model_type in calls), "監査役の工程で判定する"
    assert bool(calls) != rejected_payg, "従量課金も拒否されたengineは可否を照会しない"


def test_abandoned_audit_query_does_not_use_payg(tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch) -> None:
    """見限った鍵の照会は、受付に記録が無ければ新しい起動になり破棄されるため、従量課金を使わせない。  pyfltr: allow-comment"""
    supervisor, _orchestrator = _started(tmp_path, ops)
    _claude_rejected(supervisor, True, monkeypatch)
    ops.launch_results["audit:0"] = "unknown"
    supervisor.step(NOW + supervisor_records.AUDIT_INTERVAL_SECONDS, "gen-1")
    assert ops.arguments[-1].get("payg_only_engines") == ["claude"]
    assert "audit:0" in supervisor.state.audit_abandoned
    supervisor.state.audit_places = {"other@peer[Linux]": "other@peer"}
    del ops.launch_results["audit:0"]
    supervisor.step(NOW + supervisor_records.AUDIT_INTERVAL_SECONDS + 30, "gen-1")
    queries = [ops.arguments[i] for i, key in enumerate(ops.launches) if key == "audit:0"]
    assert len(queries) == 2 and "payg_only_engines" not in queries[1]
    assert queries[0]["extra_params"]["点検する場所"] == queries[1]["extra_params"]["点検する場所"]


def test_audit_failure_streak_and_recovery_are_recorded_for_status(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    from agent_toolkit._atk.loop import cli
    from agent_toolkit._atk.loop_state import state_file

    supervisor, _orchestrator = _started(tmp_path, ops)
    supervisor.state.periodic_origin = NOW - 24 * 3600
    t1 = NOW + supervisor_records.AUDIT_INTERVAL_SECONDS
    ops.launch_results["audit:0"] = "failed"
    supervisor.step(t1, "gen-1")
    assert supervisor.state.audit_failure_count == 1
    assert supervisor.state.audit_succeeded_at is None

    t2 = t1 + supervisor_records.AUDIT_INTERVAL_SECONDS
    ops.launch_results["audit:1"] = "failed"
    supervisor.step(t2, "gen-1")
    assert supervisor.state.audit_failure_count == 2
    assert supervisor.state.audit_last_failure_at == t2
    assert supervisor.state.audit_last_failure_reason

    raw = state_file.read(tmp_path / "supervisor") or {}
    line = cli.audit_status_line(raw, tmp_path / "supervisor")
    assert "最後の成功 なし" in line
    assert "失敗 2件" in line
    assert "最後の理由:" in line
    assert "次の試行" in line

    t3 = t2 + supervisor_records.AUDIT_INTERVAL_SECONDS
    supervisor.state.last_wake_at = t2
    supervisor.step(t3, "gen-1")
    auditor = supervisor.state.audit_session
    assert auditor is not None
    _audit_end(ops, auditor, "状態: completed\n" + supervisor_records.AUDIT_NOTHING + "\n")
    t4 = t3 + 60
    supervisor.step(t4, "gen-1")
    assert supervisor.state.audit_failure_count == 0
    assert supervisor.state.audit_last_failure_reason is None
    assert supervisor.state.audit_succeeded_at == t4

    raw_after = state_file.read(tmp_path / "supervisor") or {}
    line_after = cli.audit_status_line(raw_after, tmp_path / "supervisor")
    assert "失敗 " not in line_after
    assert "最後の理由:" not in line_after
    assert "最後の成功 なし" not in line_after


@pytest.mark.parametrize("decision", ["none", "message", "publication", "pending", "available"])
def test_only_exhausted_periodic_wakes_extend_the_interval(tmp_path, ops, monkeypatch, decision):
    supervisor, orchestrator = _started(tmp_path, ops)
    st = supervisor.state
    interval = supervisor_records.AUDIT_INTERVAL_SECONDS
    st.audit_started_at = NOW + 1
    st.last_wake_at = st.last_periodic_at = NOW + 20
    if decision in {"message", "publication"}:
        st.pending.append({"id": "m", "periodic": "publication"} if decision == "publication" else {"id": "m"})
        attempt = supervisor_records.WakeAttempt(
            session=orchestrator,
            text="伝言",
            items=["m"],
            at=NOW + 10,
            periodic={},
            rotation=None,
            cutoff=None,
            token_notice=False,
            in_turn=False,
            idle_since=None,
        )
        supervisor._accept_wake(attempt)  # noqa: SLF001
    if decision == "pending":
        st.pending.append({"id": "undelivered"})
    monkeypatch.setattr(supervisor_audit, "_execution_exhausted", lambda _: decision != "available")
    monkeypatch.setattr(supervisor, "_due_jobs", lambda _: [])
    supervisor._audit(NOW + interval + 1)  # noqa: SLF001
    if decision == "none":
        assert not _audits(ops)
        supervisor._audit(NOW + 2 * interval + 1)  # noqa: SLF001
    assert _audits(ops) == ["audit:0"]


@pytest.mark.parametrize("claude_blocked,payg,expected", [(False, False, False), (True, False, True), (True, True, False)])
def test_execution_exhaustion_follows_the_launch_judgement(monkeypatch, claude_blocked, payg, expected):
    """起動の順と可否は`launch_admission.evaluate`をそのまま使う。従量課金の巡もその結果に含む。  pyfltr: allow-comment"""
    # 判定の層（`_agents_server`）は前の層の試験からimportできないため、口が読み込む判定から型を取る。  pyfltr: allow-comment
    launch_admission: typing.Any = launch_admission_port.admissions()
    backends = launch_admission.backends

    def evaluate(_model_type, **_kwargs):
        blocked = backends.StartCandidateUnavailable("利用上限")
        rows = [
            launch_admission.Admission(("claude", "opus", "medium"), blocked if claude_blocked else None),
            launch_admission.Admission(("codex", "gpt", "medium"), blocked),
        ]
        if payg:
            rows.insert(0, launch_admission.Admission(("claude", "opus", "medium"), None, payment="only"))
        return rows

    monkeypatch.setattr(launch_admission, "evaluate", evaluate)
    assert supervisor_audit._execution_exhausted(NOW) is expected  # noqa: SLF001


@pytest.mark.parametrize(
    "outcome", ["running", "success", "failed", "expired", "another-os", "unanswered", "legacy", "stopped", "exception"]
)
def test_remote_audit_defers_only_while_covering_this_place(tmp_path, ops, monkeypatch, outcome):
    import json

    from agent_toolkit._atk.loop import cli
    from agent_toolkit._atk.loop_state import place_status

    supervisor, _ = _started(tmp_path, ops)
    local = supervisor_audit.local_key()
    interval = supervisor_records.AUDIT_INTERVAL_SECONDS
    now = NOW + interval
    calls = []

    def query():
        calls.append(1)
        if outcome == "exception":
            raise OSError("offline")
        state = {"unanswered": place_status.UNANSWERED, "stopped": place_status.STOPPED}.get(outcome, place_status.RUNNING)
        audit = {
            "age": interval if outcome == "expired" else 20,
            "status": outcome if outcome in ("failed", "running") else "success",
            "places": [local.split("[")[0] + "[Other]" if outcome == "another-os" else local],
        }
        return [place_status.RemoteState("ssh-alias", "aki@remote", state, "Linux", None if outcome == "legacy" else audit)]

    monkeypatch.setattr(ops, "audit_remotes", query)
    supervisor.step(now, "gen-1")
    if outcome in ("running", "success"):
        assert not _audits(ops)
        assert "aki@remote[Linux]" in cli.audit_status_line(vars(supervisor.state), supervisor.directory)
        outcome = "stopped"
        supervisor.step(now + 599, "gen-1")
        assert not _audits(ops) and len(calls) == 1
        supervisor.step(now + 600, "gen-1")
        assert len(calls) == 2
    assert _audits(ops) == ["audit:0"]
    targets = json.loads(ops.arguments[-1]["extra_params"]["点検する場所"])
    assert targets[local] == ""
    assert ("aki@remote[Linux]" in targets) == (outcome not in ("unanswered", "stopped", "exception"))
    auditor = supervisor.state.audit_session
    assert auditor
    _audit_end(ops, auditor, f"状態: completed\n点検できた場所: {local}, unknown\n")
    supervisor.step(now + 610, "gen-1")
    assert supervisor.state.audit_places == {local: ""}


def test_pace_protection_also_extends_periodic_interval(tmp_path, ops, monkeypatch):
    supervisor, _ = _started(tmp_path, ops)
    st = supervisor.state
    st.audit_started_at = NOW + 1
    st.last_wake_at = st.last_periodic_at = NOW + 20
    monkeypatch.setattr(supervisor, "_due_jobs", lambda _: [])
    monkeypatch.setattr(supervisor_audit, "_execution_exhausted", lambda _: False)
    monkeypatch.setattr(supervisor_audit, "_paced", lambda _: True)
    supervisor._audit(NOW + 3601)
    assert not _audits(ops)
    supervisor._audit(NOW + 7201)
    assert _audits(ops) == ["audit:0"]


@pytest.mark.parametrize(
    ("reached", "stale", "blocked", "expected"),
    [(False, False, True, True), (False, False, False, False), (True, False, True, False), (False, True, True, False)],
)
def test_paced_requires_a_fresh_pace_block(monkeypatch, reached, stale, blocked, expected):
    observed_at = NOW - claude_quota_guard.STALE_SECONDS - 1 if stale else NOW
    window = {"observed_at": observed_at, "resets_at": NOW + 7200}
    prediction = usage_forecast.LimitTime("exhausted", at=NOW + 3600)
    launch_admission: typing.Any = launch_admission_port.admissions()
    block = launch_admission.Admission(("claude", "", ""), None, cause="reached" if reached else "pace")
    monkeypatch.setattr(claude_quota_guard, "observed", lambda *, now: (window, prediction))
    monkeypatch.setattr(launch_admission, "claude_new_work_block", lambda: block if blocked else None)
    assert supervisor_audit._paced(NOW) is expected
