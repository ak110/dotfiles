from __future__ import annotations

import datetime
import json
import os
import pathlib

import pytest

from agent_toolkit._atk import lane_records
from agent_toolkit._atk.loop import lane_review_rounds, lane_timeline, snapshot
from agent_toolkit._common import state_paths

NOW = 1_796_640_000
LANE = "lane-20261207-100000-001"
HEAD = "a" * 40
PLAN = "/plans/plan.md"


def _report(reports: pathlib.Path, offset: int, phase: str, review: str | None = None, *, merge: bool = True) -> None:
    payload: dict[str, object] = {"lane_id": LANE, "phase": phase, "head": HEAD, "summary": "要約"}
    if review is not None:
        payload["review"] = {"verdict": "pass", "record": review, "head": HEAD}
    if phase == "plan_ready":
        payload.update({"plan_files": [PLAN], "merge": merge})
    (reports / f"{LANE}-{(NOW - offset) * 1_000_000_000}-{phase}.json").write_text(json.dumps(payload), encoding="utf-8")


def _verification(record: dict[str, object], key: str, run: str, offset: int, exit_code: int, **measured: object) -> None:
    path = lane_records.integration_directory(record) / key / run / "record.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"child_exit_code": exit_code, "timed_out": False, **measured}), encoding="utf-8")
    os.utime(path, (NOW - offset, NOW - offset))


def _session(state_root: pathlib.Path, name: str, lane: str) -> None:
    """レーン担当の会話の記録。実行レビューの会話は、起動元のこの会話でレーンに結び付く。  pyfltr: allow-comment"""
    directory = state_root / "agents-server" / "sessions"
    directory.mkdir(parents=True, exist_ok=True)
    info = {
        "task_role": "exec.subagent.md",
        "prompt": f"次の文書の手順を実行せよ。\n入力:\n担当種別: レーン担当\nレーン識別子: {lane}\n",
    }
    (directory / f"{name}.json").write_text(
        json.dumps({"version": 2, "handoff_info": info}, ensure_ascii=False), encoding="utf-8"
    )


def _return_body(remaining: int = 0) -> str:
    return (
        f"状態: completed\nレビューHEAD: {HEAD}\n未解決の指摘数: {remaining}\n"
        f"レビュー開始時点: {HEAD}\n再レビュー: {'要' if remaining else '不要'}（テストコード）"
    )


def _review_session(rounds: int) -> dict:
    return {
        "prompt": f"次の文書の手順を実行せよ。\n入力:\n計画: {PLAN}\n対象HEAD: {HEAD}\nround: 1",
        "task_role": "exec-review.subagent.md",
        "status": "completed",
        "turn_seq": rounds,
        "followup_prompts": [f"再レビューせよ\nround: {number}\n対象HEAD: {HEAD}" for number in range(2, rounds + 1)],
        "final_responses": [[number, _return_body()] for number in range(1, rounds + 1)],
    }


def _setup(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, object], pathlib.Path]:
    state_root = tmp_path / "state"
    monkeypatch.setattr(state_paths, "state_dir", lambda: state_root)
    directory = lane_records.record_directory("/tmp/dotfiles/.git", "develop")
    reports = directory / "reports"
    reports.mkdir(parents=True)
    record_path = directory / f"{LANE}.json"
    record: dict[str, object] = {
        "lane": LANE,
        "record_path": str(record_path),
        "lane_started_at": datetime.datetime.fromtimestamp(NOW - 10_800, tz=datetime.UTC).isoformat(),
    }
    # 起動 -3h、plan_ready -2h50m、integration_ready -2h15m と -1h、integrated -20m。  # pyfltr: allow-comment
    _report(reports, 10_200, "plan_ready")
    _report(reports, 8_100, "integration_ready", review="/reviews/r1.md")
    _report(reports, 3_600, "integration_ready", review="/reviews/r2.md")
    _report(reports, 1_200, "integrated")
    # 別のレーンの報告は混ぜない。  # pyfltr: allow-comment
    (reports / f"{LANE}-extra-{(NOW - 60) * 1_000_000_000}-plan_ready.json").write_text("{}", encoding="utf-8")
    _verification(record, "verification-0-aaaa", "atk-command-1", 7_000, 1)
    _verification(record, "verification-0-aaaa", "atk-command-2", 2_400, 0)
    _verification(record, "verification-project-0-bbbb", "atk-command-3", 2_000, 0)
    _verification(record, "wis_x-cccc", "atk-command-4", 1_500, 1)
    _session(state_root, "s1", LANE)
    _session(state_root, "s3", "lane-other")
    return record, record_path


def test_timeline_reports_stage_times_waits_and_counts(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record, record_path = _setup(tmp_path, monkeypatch)
    timeline = lane_timeline.collect(record, record_path, NOW, review_sessions=[("review", _review_session(2))])

    assert [(stage["phase"], stage["at"]) for stage in timeline["stages"]] == [
        ("started", NOW - 10_800),
        ("plan_ready", NOW - 10_200),
        ("integration_ready", NOW - 8_100),
        ("integration_ready", NOW - 3_600),
        ("integrated", NOW - 1_200),
    ]
    assert [stage["since_previous_seconds"] for stage in timeline["stages"]] == [None, 600, 2_100, 4_500, 2_400]
    assert timeline["ready_to_integrated_seconds"] == 6_900
    assert timeline["ready_to_integrated_running"] is False
    assert timeline["integration_ready_count"] == 2
    assert timeline["verification_runs"] == 3
    assert timeline["verification_failures"] == [NOW - 7_000]
    assert timeline["review_count"] == 2


def test_verification_steps_use_measured_time_and_fall_back_to_file_time(tmp_path: pathlib.Path) -> None:
    record: dict[str, object] = {"lane": LANE, "record_path": str(tmp_path / f"{LANE}.json")}
    started = datetime.datetime.fromtimestamp(NOW - 5_000, datetime.UTC).isoformat()
    timing = {"started_at": started, "finished_at": None, "elapsed": 296.5}
    measured = {"timing": timing, "argv_digest": "sha256-json-v1:x"}
    _verification(record, "verification-0-0123abcd", "atk-command-1", 9_000, 0)
    _verification(record, "verification-project-0-0123abcd", "atk-command-2", 100, 1, **measured)
    _verification(record, "verification-1-0123abcd", "atk-command-3", 50, 0, reused_from="/tmp/record.json", **measured)

    timeline = lane_timeline.collect(record, tmp_path / f"{LANE}.json", NOW)

    common = {"argv_digest": "sha256-json-v1:x", "started_at": NOW - 5_000, "elapsed": 296.5}
    assert timeline["verification_steps"] == [
        {
            "step": "verification-0",
            "argv_digest": None,
            "started_at": None,
            "elapsed": None,
            "at": NOW - 9_000,
            "failed": False,
            "reused": False,
        },
        {"step": "verification-project-0", **common, "at": NOW - 4_703.5, "failed": True, "reused": False},
        {"step": "verification-1", **common, "at": NOW - 50, "failed": False, "reused": True},
    ]
    assert timeline["verification_failures"] == [NOW - 4_703.5]


@pytest.mark.parametrize(
    ("latest", "kind"),
    [
        ("context_handoff", "context_handoff"),
        ("external_wait", "external_wait"),
        ("other", None),
        ("other_lane", None),
        ("wrong_phase", None),
        ("corrupt", None),
        ("missing", None),
        ("newer_phase", None),
    ],
)
def test_timeline_only_displays_current_valid_handoff_or_external_wait(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, latest: str, kind: str | None
) -> None:
    record, record_path = _setup(tmp_path, monkeypatch)
    reports = lane_timeline.lane_report.reports_directory(record_path)
    prior = reports / f"{LANE}-{(NOW - 60) * 1_000_000_000}-blocked.json"
    raw = {
        "lane_id": LANE,
        "phase": "blocked",
        "head": HEAD,
        "summary": "担当を交代",
        "blocker": {"kind": "context_handoff", "detail": "表示に載せない状況の詳細"},
    }
    prior.write_text(json.dumps(raw), encoding="utf-8")
    waiting = {**raw, "blocker": {"kind": "external_wait", "detail": "表示に載せない状況の詳細"}}
    prior_wait = reports / f"{LANE}-{(NOW - 45) * 1_000_000_000}-blocked.json"
    prior_wait.write_text(json.dumps(waiting), encoding="utf-8")
    phase = "plan_ready" if latest == "newer_phase" else "blocked"
    current = reports / f"{LANE}-{(NOW - 30) * 1_000_000_000}-{phase}.json"
    entries = [*lane_timeline.report_entries(record_path, LANE), (NOW - 30, phase, current)]
    if latest == "external_wait":
        raw = waiting
    if latest == "other":
        raw["blocker"] = {"kind": "other", "detail": "外部の完了を待つ旧来の報告"}
    if latest == "other_lane":
        raw["lane_id"] = "lane-other"
    if latest == "wrong_phase":
        raw["phase"] = "plan_ready"
    if latest != "missing":
        current.write_text("{" if latest == "corrupt" else json.dumps(raw), encoding="utf-8")
    timeline = lane_timeline.collect(record, record_path, NOW, entries)
    stages = timeline["stages"]
    assert stages[-1]["phase"] == phase
    assert stages[-1].get("blocker_kind") == kind
    assert all("blocker_kind" not in stage for stage in stages[:-1])
    output = "\n".join(snapshot._timeline_lines(timeline))
    for displayed in ("context_handoff", "external_wait"):
        assert (f"blocked ({displayed})" in output) is (kind == displayed)
    assert "表示に載せない状況の詳細" not in json.dumps(timeline, ensure_ascii=False)
    retired = lane_timeline.collect(record, pathlib.Path(), NOW, entries)
    assert "blocker_kind" not in retired["stages"][-1]


def test_timeline_marks_missing_records_as_unrecorded(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record, record_path = _setup(tmp_path, monkeypatch)
    for path in lane_records.integration_directory(record).rglob("record.json"):
        path.write_text("{", encoding="utf-8")
    missing = {**record, "lane": "lane-none", "lane_started_at": None}

    timeline = lane_timeline.collect(missing, record_path, NOW)
    broken = lane_timeline.collect(record, record_path, NOW)

    assert timeline["stages"] == [{"phase": "started", "at": None, "since_previous_seconds": None}]
    assert timeline["ready_to_integrated_seconds"] is None
    assert broken["verification_runs"] is None
    lines = snapshot._timeline_lines(timeline)  # noqa: SLF001
    assert lines[0] == "  段階: 起動 未記録 → 報告 未記録"
    assert "統合準備から統合まで 未記録" in lines[1]


def test_timeline_running_lane_counts_wait_until_now(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record, record_path = _setup(tmp_path, monkeypatch)
    next(lane_timeline.lane_report.reports_directory(record_path).glob("*-integrated.json")).unlink()

    timeline = lane_timeline.collect(record, record_path, NOW, review_sessions=[("review", _review_session(2))])

    assert timeline["ready_to_integrated_seconds"] == 8_100
    assert timeline["ready_to_integrated_running"] is True
    text = "\n".join(snapshot._timeline_lines(timeline))  # noqa: SLF001
    assert "統合準備から現在まで 2時間15分（未統合）" in text
    assert "統合時検証 3回・失敗 1回" in text
    assert "実行レビュー 2回" in text


def test_reused_lane_reports_wait_of_the_latest_cycle(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record, record_path = _setup(tmp_path, monkeypatch)
    _report(lane_timeline.lane_report.reports_directory(record_path), 600, "integration_ready", review="/reviews/r3.md")

    timeline = lane_timeline.collect(record, record_path, NOW, review_sessions=[("review", _review_session(3))])

    assert timeline["ready_to_integrated_seconds"] == 600, "統合の後の再度の統合準備から現在までを数える"
    assert timeline["ready_to_integrated_running"] is True
    assert timeline["integration_ready_count"] == 3
    assert timeline["review_count"] == 3


def test_snapshot_counts_recorded_rounds_not_ready_reports(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record, record_path = _setup(tmp_path, monkeypatch)
    directory = state_paths.state_dir() / "agents-server" / "sessions"
    for name, parent, role in (
        ("review", "s1", "exec-review.subagent.md"),
        ("other-lane", "s3", "exec-review.subagent.md"),
        ("ui-review", "s1", "ui-ux-review.subagent.md"),
    ):
        info = {**_review_session(5), "task_role": role}
        payload = {"launcher_session_id": parent, "handoff_info": info}
        (directory / f"{name}.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    sessions = lane_review_rounds.collect_sessions(state_paths.state_dir(), {LANE}, None).reviews
    item = snapshot._lane_row(record, record_path, [], NOW, sessions)  # noqa: SLF001
    assert json.loads(json.dumps(item))["timeline"]["review_count"] == 5
    text = " ".join(snapshot._timeline_lines(item["timeline"]))  # noqa: SLF001
    assert "統合準備 2回" in text
    assert "実行レビュー 5回" in text

    broken = {**_review_session(5), "final_responses": _review_session(5)["final_responses"][1:]}
    assert lane_timeline.collect(record, record_path, NOW, review_sessions=[("review", broken)])["review_count"] is None
    different_head = "b" * 40
    for followups in (
        ["元の返却をもう一度送ってください"],
        [f"再レビューせよ\nround: 2\n対象HEAD: {different_head}"],
    ):
        broken = {**_review_session(2), "followup_prompts": followups}
        assert lane_timeline.collect(record, record_path, NOW, review_sessions=[("review", broken)])["review_count"] is None
    assert lane_timeline.collect(record, record_path, NOW, review_sessions=[])["review_count"] is None


def test_reviews_of_runner_agents_are_counted_once(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(tmp_path, monkeypatch)
    review = {**_review_session(2), "task_role": "exec-review.subagent.md", "launcher_session_id": "s1"}
    stale = {"launcher_session_id": "s1", "handoff_info": {**_review_session(1), "task_role": "exec-review.subagent.md"}}
    directory = state_paths.state_dir() / "agents-server" / "sessions"
    (directory / "review.json").write_text(json.dumps(stale, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(lane_review_rounds.runner_records_port, "launch_records", lambda _root: {"review": review})

    sessions = lane_review_rounds.collect_sessions(state_paths.state_dir(), {LANE}, None).reviews
    assert [(name, info["followup_prompts"]) for name, info in sessions[LANE]] == [("review", review["followup_prompts"])]


def test_no_merge_plan_distinguishes_zero_from_missing(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record, record_path = _setup(tmp_path, monkeypatch)
    directory = lane_timeline.lane_report.reports_directory(record_path)
    for path in directory.glob("*.json"):
        path.unlink()
    _report(directory, 10_200, "plan_ready", merge=False)

    assert lane_timeline.collect(record, record_path, NOW, review_sessions=[])["review_count"] == 0
    assert lane_timeline.collect(record, record_path, NOW)["review_count"] is None


@pytest.mark.parametrize("problem", [None, "missing", "duplicate", "wrong-head", "unreadable"])
def test_snapshot_counts_long_formal_review_originals(tmp_path, monkeypatch, problem):
    record, record_path = _setup(tmp_path, monkeypatch)
    reports = lane_timeline.lane_report.reports_directory(record_path)
    for path in reports.glob("*-integration_ready.json"):
        path.unlink()
    monkeypatch.setattr("agent_toolkit._atk.managed_temp.find_session_temp", lambda _session: tmp_path)
    short, long = (tmp_path / f"original-{n}.md" for n in (1, 2))
    short.write_text(_return_body(1), encoding="utf-8")
    _report(reports, 600, "integration_ready", review=str(long))
    readers = {"files": {f"docs/{i:04}.md": {"sessions": ["reviewer"]} for i in range(600)}, "external": {}}
    base = _return_body()
    if problem == "missing":
        base = base.replace(f"レビュー開始時点: {HEAD}\n", "")
    elif problem == "wrong-head":
        base = base.replace(f"レビューHEAD: {HEAD}", f"レビューHEAD: {'b' * 40}")
    body = base.replace("レビュー開始時点:", f"読者別探索: {json.dumps(readers)}\nレビュー開始時点:", 1)
    if problem == "duplicate":
        body += f"\nレビューHEAD: {HEAD}"
    if problem == "missing":
        body = f"読者別探索: {json.dumps(readers)}\n{body}"
    if problem != "unreadable":
        long.write_text(body, encoding="utf-8")
        assert body.encode().index("再レビュー:".encode()) > 16 * 1024
    formal = _review_session(2)
    formal["final_responses"] = [[n, f"状態: completed\n正式原本: {path}"] for n, path in enumerate((short, long), 1)]

    row = snapshot._lane_row(record, record_path, [], NOW, {LANE: [("review", formal)]})  # noqa: SLF001
    assert row["timeline"]["review_count"] == (2 if problem is None else None)


def test_no_merge_review_counts_formal_results_with_one_ready_report(tmp_path, monkeypatch):
    record, record_path = _setup(tmp_path, monkeypatch)
    directory = lane_timeline.lane_report.reports_directory(record_path)
    for path in directory.glob("*.json"):
        path.unlink()
    _report(directory, 10_200, "plan_ready", merge=False)
    _report(directory, 3_600, "integration_ready", review="/reviews/r3.md", merge=False)
    formal = _review_session(3)
    formal["final_responses"] = [[round_number, _return_body(3 - round_number)] for round_number in range(1, 4)]
    sessions = [("review", formal), ("review", formal)]
    timeline = lane_timeline.collect(record, record_path, NOW, review_sessions=sessions)
    assert timeline["review_count"] == 3
    assert timeline["integration_ready_count"] == 1
    text = " ".join(snapshot._timeline_lines(timeline))  # noqa: SLF001
    assert "統合準備 1回" in text and "実行レビュー 3回" in text
    broken = {**formal, "final_responses": formal["final_responses"][1:]}
    assert lane_timeline.collect(record, record_path, NOW, review_sessions=[("review", broken)])["review_count"] is None

    independent = _review_session(1)
    timeline = lane_timeline.collect(record, record_path, NOW, review_sessions=[*sessions, ("independent", independent)])
    assert timeline["review_count"] == 4


@pytest.mark.parametrize("merge", [False, True])
@pytest.mark.parametrize("file_result", [False, True])
def test_reviews_do_not_count_partial_or_blocked_results(tmp_path, monkeypatch, merge, file_result):
    record, record_path = _setup(tmp_path, monkeypatch)
    directory = lane_timeline.lane_report.reports_directory(record_path)
    for path in directory.glob("*.json"):
        path.unlink()
    _report(directory, 10_200, "plan_ready", merge=merge)
    original = tmp_path / "original.md"
    monkeypatch.setattr("agent_toolkit._atk.managed_temp.find_session_temp", lambda _session: tmp_path)
    report_body = f"状態: completed\n正式原本: {original}"
    if file_result:
        original.write_text(_return_body(1), encoding="utf-8")
    formal = _review_session(1)
    formal["final_responses"] = [[1, report_body if file_result else _return_body(1)]]
    timeline = lane_timeline.collect(record, record_path, NOW, review_sessions=[("review", formal)])
    assert timeline["review_count"] == 1
    assert "実行レビュー 1回" in " ".join(snapshot._timeline_lines(timeline))  # noqa: SLF001

    for incomplete in [
        f"レビューHEAD: {HEAD}\n未解決の指摘数: 0",
        _return_body() + "\n続行できない区分: 対象がない",
        _return_body().replace("レビュー開始時点:", "別の欄:"),
    ]:
        if file_result:
            original.write_text(incomplete, encoding="utf-8")
        else:
            formal["final_responses"] = [[1, incomplete]]
        timeline = lane_timeline.collect(record, record_path, NOW, review_sessions=[("review", formal)])
        assert timeline["review_count"] is None
        assert "実行レビュー 未記録" in " ".join(snapshot._timeline_lines(timeline))  # noqa: SLF001
