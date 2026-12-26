import datetime
import json
import pathlib
import re

import pytest

from agent_toolkit._atk import run_skill_batch_observation as observation
from agent_toolkit._atk.wi import add
from agent_toolkit._common import review_batch_observation as rules
from agent_toolkit._common import session_record_paths, session_review, session_review_analysis

_RUN = "a" * 32
_REPORT = "20261129-120000-001.md"
_TIME = "2026-11-29T03:00:00+00:00"
_LOG = "20261129-120000-agent-toolkit_review-session_batch-01234567.log"


def _event(command, output="", code=0):
    return {
        "type": "item.completed",
        "item": {"type": "command_execution", "command": command, "exit_code": code, "aggregated_output": output},
    }


def _append(log, *events):
    with log.open("a", encoding="utf-8") as stream:
        for event in events:
            stream.write("[stdout] " + json.dumps(event, ensure_ascii=False) + "\n")


def _finish(log, attempt, root, *, complete=True):
    with log.open("a", encoding="utf-8") as stream:
        observation.finish(attempt, stream, log, str(root), complete=complete, session_id=_RUN, plugin_root=root)
    text = log.read_text(encoding="utf-8").splitlines()[-1].removeprefix(rules.LOG_PREFIX)
    return {item["item"]: item["verdict"] for item in json.loads(text)["items"]}


@pytest.mark.parametrize(
    ("resume", "completed", "saved", "aggregate", "report"),
    [
        (False, (), "add", ("実施を確認",), "実施を確認"),
        (False, ("review-adoption",), "edit", ("対象外",), "実施を確認"),
        (True, tuple(rules.AGGREGATES), "edit", ("対象外",), "実施を確認"),
        (True, tuple(rules.AGGREGATES), "old", ("対象外",), "未観測"),
        (True, tuple(rules.AGGREGATES), "none", ("対象外",), "明確な未達"),
    ],
)
def test_current_attempt(tmp_path, monkeypatch, resume, completed, saved, aggregate, report):
    log = tmp_path / _LOG
    _append(log, _event("atk run-script review-adoption"))
    for item in (key for key in rules.ITEMS if key.endswith(".md")):
        path = tmp_path / "skills" / item
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(f"本文 {item}\n", encoding="utf-8")
    manifest = tmp_path / "batch.json"
    session_review.write(
        manifest,
        {"run_id": _RUN, "status": "running", "manifest_path": str(manifest), "targets": [], "prepared": []},
    )
    analysis = session_review.batch_analysis_path(manifest)
    analysis.write_text(
        "## 横断の集計\n\n"
        + "".join(
            f"- {label}: {'確定: 結果あり' if cmd in completed else '未着手'}\n" for cmd, label in rules.AGGREGATES.items()
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(session_review_analysis, "unfinished", lambda **_: () if resume else ("対象",))
    monkeypatch.setattr(observation, "_now", lambda: _TIME)
    stop = tmp_path / "stop.log"
    monkeypatch.setattr(session_record_paths, "stop_log_path", lambda _: stop)
    attempt = observation.start(manifest, log)
    monkeypatch.setattr(observation, "_has_report_identity", lambda notes, name, run_id: name == _REPORT and run_id == _RUN)
    for item in (rules.ANSWER_TRANSITIONS, rules.BATCH_PLAYBOOK, rules.REPORT_PLAYBOOK):
        path = tmp_path / "skills" / item
        _append(log, _event(f"cat {path}", path.read_text(encoding="utf-8")))
    root = pathlib.Path(__file__).resolve().parents[2] / "skills"
    source = (root / rules.BATCH_PLAYBOOK).read_text(encoding="utf-8")
    for command in re.findall(r"`atk run-script (review-[a-z-]+) -- ", source):
        if command not in completed:
            _append(log, _event(f"/bin/bash -lc 'atk run-script {command} -- --since 2026-11-22'"))
    if saved == "add":
        _append(log, _event("atk wi add uwi --body-file report.md", f"成功: 1件を報告として保存した\n  ~/notes/{_REPORT}\n"))
    elif saved == "edit":
        _append(log, _event(f"atk wi edit {_REPORT} --body-file report.md", f"成功: 編集を反映した: {_REPORT}\n"))
    else:
        _append(
            log,
            _event(f"atk wi edit {_REPORT} --body-file report.md --dry-run", f"成功: 編集を反映した: {_REPORT}\n"),
            _event(
                "atk wi edit 20261129-120000-002.md --body-file report.md", "成功: 編集を反映した: 20261129-120000-002.md\n"
            ),
        )
    stopped_at = (datetime.datetime.fromisoformat(_TIME) + datetime.timedelta(seconds=1)).astimezone()
    decision = "warn_run_skill_report_unsaved" if saved == "none" else "approve_run_skill_report_saved"
    stop.write_text(f"{stopped_at.replace(tzinfo=None).isoformat()} decision={decision}\n", encoding="utf-8")
    _append(log, {"type": "turn.completed"})
    found = _finish(log, attempt, tmp_path)
    assert found[rules.ANSWER_TRANSITIONS] == found[rules.BATCH_PLAYBOOK] == found[rules.REPORT_PLAYBOOK] == "実施を確認"
    assert tuple(found[command] for command in rules.AGGREGATES) == aggregate
    assert found[rules.REPORT] == report


@pytest.mark.parametrize("analysis_text", [None, "## 対象\n", "## 横断の集計\n- 採否集計: 不明\n"])
def test_success_does_not_supply_missing_initial_aggregate_status(tmp_path, monkeypatch, analysis_text):
    manifest = tmp_path / "batch.json"
    session_review.write(manifest, {"run_id": _RUN, "status": "running", "targets": [], "prepared": []})
    if analysis_text is not None:
        session_review.batch_analysis_path(manifest).write_text(analysis_text, encoding="utf-8")
    monkeypatch.setattr(session_review_analysis, "unfinished", lambda **_: ("対象",))
    log = tmp_path / _LOG
    log.touch()
    attempt = observation.start(manifest, log)
    _append(log, *[_event(f"atk run-script {command}") for command in rules.AGGREGATES], {"type": "turn.completed"})
    found = _finish(log, attempt, tmp_path)
    assert set(found[command] for command in rules.AGGREGATES) == {"未観測"}


def test_saved_report_without_stop_record_does_not_retry_sync(tmp_path, monkeypatch):
    def no_recheck(*_args, **_kwargs):
        pytest.fail("観測のために同期を照会した")

    monkeypatch.setattr(add, "check_run_report_sync", no_recheck)
    monkeypatch.setattr(observation, "_has_report_identity", lambda *_: True)
    monkeypatch.setattr(session_record_paths, "stop_log_path", lambda _: tmp_path / "missing.log")
    log = tmp_path / _LOG
    _append(
        log,
        _event(f"atk wi edit {_REPORT} --body-file report.md", f"成功: 編集を反映した: {_REPORT}\n"),
        {"type": "turn.completed"},
    )
    attempt = observation.Attempt(_RUN, _TIME, 0, dict.fromkeys(rules.ITEMS, True), tmp_path)
    assert _finish(log, attempt, tmp_path)[rules.REPORT] == "未観測"


@pytest.mark.parametrize("state", ["missing", "previous", "rejected", "confirmed"])
def test_synced_report_uses_the_existing_stop_result(tmp_path, monkeypatch, state):
    stop = tmp_path / "stop.log"
    monkeypatch.setattr(session_record_paths, "stop_log_path", lambda _: stop)
    started = datetime.datetime.fromisoformat(_TIME).astimezone().replace(tzinfo=None)
    if state != "missing":
        checked_at = started + datetime.timedelta(seconds=-1 if state == "previous" else 1)
        stop.write_text(f"{checked_at.isoformat()} decision=approve_run_skill_report_saved\n", encoding="utf-8")
        if state == "rejected":
            with stop.open("a", encoding="utf-8") as stream:
                stream.write(f"{checked_at.isoformat()} decision=warn_run_skill_report_unsaved run_id={_RUN}\n")
    monkeypatch.setattr(observation, "_has_report_identity", lambda *_: True)
    log = tmp_path / _LOG
    _append(
        log,
        _event(f"atk wi edit {_REPORT} --body-file report.md", f"成功: 編集を反映した: {_REPORT}\n"),
        {"type": "turn.completed"},
    )
    attempt = observation.Attempt(_RUN, _TIME, 0, dict.fromkeys(rules.ITEMS, True), tmp_path)
    assert _finish(log, attempt, tmp_path)[rules.REPORT] == ("実施を確認" if state == "confirmed" else "未観測")


@pytest.mark.parametrize("complete", [True, False])
def test_incomplete_and_failed_evidence(tmp_path, complete):
    log = tmp_path / _LOG
    path = tmp_path / "skills" / rules.BATCH_PLAYBOOK
    path.parent.mkdir(parents=True)
    path.write_text("先頭\n末尾\n", encoding="utf-8")
    _append(
        log,
        _event(f"sed -n '1,1p' {path}", "先頭\n"),
        _event("atk run-script review-adoption", code=2),
    )
    if complete:
        _append(log, {"type": "turn.completed"})
    attempt = observation.Attempt(_RUN, _TIME, 0, dict.fromkeys(rules.ITEMS, True), tmp_path)
    found = _finish(log, attempt, tmp_path, complete=complete)
    expected = "明確な未達" if complete else "未観測"
    assert found[rules.BATCH_PLAYBOOK] == found["review-adoption"] == expected


def test_joined_commands_do_not_prove_an_aggregate(tmp_path):
    log = tmp_path / _LOG
    _append(log, _event("atk run-script review-adoption && printf 完了"), {"type": "turn.completed"})
    attempt = observation.Attempt(_RUN, _TIME, 0, dict.fromkeys(rules.ITEMS, True), tmp_path)
    assert _finish(log, attempt, tmp_path)["review-adoption"] == "未観測"


def test_summary_reads_records_that_still_have_a_dropped_item(tmp_path, monkeypatch):
    log = tmp_path / _LOG
    monkeypatch.setattr(observation, "_now", lambda: _TIME)
    observation.childless(log, _RUN)
    since = datetime.datetime.fromisoformat(_TIME)
    current = rules.summarize(tmp_path, since, since + datetime.timedelta(days=7))
    row = json.loads(log.read_text(encoding="utf-8").removeprefix(rules.LOG_PREFIX))
    row["items"].append({"item": "review-second-round", "verdict": "明確な未達", "reason": "前の記録"})
    log.write_text(rules.LOG_PREFIX + json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
    assert current["intervals"] == 1
    assert rules.summarize(tmp_path, since, since + datetime.timedelta(days=7)) == current


def test_summary_distinguishes_resumes_and_childless_finalization(tmp_path, monkeypatch):
    log = tmp_path / _LOG
    monkeypatch.setattr(observation, "_now", lambda: _TIME)
    observation.childless(log, _RUN)
    first = log.read_text(encoding="utf-8")
    with log.open("a", encoding="utf-8") as stream:
        stream.write(first)
    offset = log.stat().st_size
    stop = tmp_path / "stop.log"
    monkeypatch.setattr(session_record_paths, "stop_log_path", lambda _: stop)
    stopped = (datetime.datetime.fromisoformat(_TIME) + datetime.timedelta(seconds=1)).astimezone().replace(tzinfo=None)
    stop.write_text(f"{stopped.isoformat()} decision=warn_run_skill_report_unsaved run_id={_RUN}\n", encoding="utf-8")
    _append(log, _event("atk run-script review-adoption"), {"type": "turn.completed"})
    _finish(log, observation.Attempt(_RUN, _TIME, offset, dict.fromkeys(rules.ITEMS, True), tmp_path), tmp_path)
    since = datetime.datetime.fromisoformat(_TIME)
    summary = rules.summarize(tmp_path, since, since + datetime.timedelta(days=7))
    assert summary["intervals"] == 2
    assert summary["expected"] == 5
    assert summary["counts"] == {"対象外": 5, "実施を確認": 1, "未観測": 0, "明確な未達": 4}
    assert summary["confirmed_ratio"] == 1 / 5
    with log.open("a", encoding="utf-8") as stream:
        stream.write(rules.LOG_PREFIX + "{\n")
    damaged = rules.summarize(tmp_path, since, since + datetime.timedelta(days=7))
    assert damaged == {**summary, "malformed_rows": 1}


def test_claude_pairs_results_and_requires_current_reads_after_compaction(tmp_path):
    log = tmp_path / _LOG
    path = tmp_path / "skills" / rules.BATCH_PLAYBOOK
    path.parent.mkdir(parents=True)
    path.write_text("手順書の全文\n", encoding="utf-8")
    _append(
        log,
        _event(f"cat {path}", "手順書の全文\n"),
        {"type": "system", "subtype": "compact_boundary"},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "tool_use", "id": "a", "name": "Bash", "input": {"command": "atk run-script review-adoption"}},
                    {"type": "tool_use", "id": "b", "name": "Bash", "input": {"command": "atk run-script review-adoption"}},
                ]
            },
        },
        {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "a", "is_error": False, "content": "集計"}]},
        },
        {"type": "result", "subtype": "success"},
    )
    attempt = observation.Attempt(_RUN, _TIME, 0, dict.fromkeys(rules.ITEMS, True), tmp_path)
    found = _finish(log, attempt, tmp_path)
    assert found[rules.BATCH_PLAYBOOK] == "未観測"
    assert found["review-adoption"] == "実施を確認"


@pytest.mark.parametrize(
    ("check", "difference", "saved", "expected"),
    [
        ("saved", 100, True, "実施を確認"),
        ("saved", -100, True, "未観測"),
        ("missing", 100, False, "未観測"),
        ("error", 100, False, "未観測"),
        ("unsaved", 100, False, "明確な未達"),
    ],
)
def test_stop_report_evidence_distinguishes_same_second_attempts(tmp_path, monkeypatch, check, difference, saved, expected):
    log = tmp_path / _LOG
    stop = tmp_path / "stop.log"
    monkeypatch.setattr(session_record_paths, "stop_log_path", lambda _: stop)
    monkeypatch.setattr(observation, "_has_report_identity", lambda *_: True)
    started = datetime.datetime.fromisoformat(_TIME).replace(microsecond=500_000)
    checked_at = started + datetime.timedelta(microseconds=difference)
    stamp = started.astimezone().replace(tzinfo=None, microsecond=0).isoformat()
    decision = "approve_run_skill_report_saved" if check == "saved" else "warn_run_skill_report_unsaved"
    if check != "missing":
        stop.write_text(
            f"{stamp} decision={decision} run_id={_RUN} checked_at={checked_at.isoformat()} report_check={check}\n",
            encoding="utf-8",
        )
    if saved:
        _append(log, _event(f"atk wi edit {_REPORT} --body-file report.md", f"成功: 編集を反映した: {_REPORT}\n"))
    _append(log, {"type": "turn.completed"})
    attempt = observation.Attempt(_RUN, started.isoformat(), 0, dict.fromkeys(rules.ITEMS, True), tmp_path)
    assert _finish(log, attempt, tmp_path)[rules.REPORT] == expected


@pytest.mark.parametrize(("is_error", "expected"), [(False, "実施を確認"), (True, "明確な未達")])
def test_claude_skill_invocation_is_body_delivery_evidence(tmp_path, is_error, expected):
    log = tmp_path / _LOG
    batch_path = tmp_path / "skills" / rules.BATCH_PLAYBOOK
    batch_path.parent.mkdir(parents=True, exist_ok=True)
    batch_path.write_text("バッチ手順書\n", encoding="utf-8")
    _append(
        log,
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "tool_use", "id": "a", "name": "Skill", "input": {"skill": "agent-toolkit:manage-wi"}},
                    {"type": "tool_use", "id": "b", "name": "Read", "input": {"file_path": str(batch_path)}},
                ]
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {"type": "tool_result", "tool_use_id": "a", "is_error": is_error, "content": "起動"},
                    {
                        "type": "tool_result",
                        "tool_use_id": "b",
                        "is_error": False,
                        "content": {"file": {"content": "バッチ手順書\n"}},
                    },
                ]
            },
        },
        {"type": "result", "subtype": "success"},
    )
    attempt = observation.Attempt(_RUN, _TIME, 0, dict.fromkeys(rules.ITEMS, True), tmp_path)
    found = _finish(log, attempt, tmp_path)
    assert found[rules.ANSWER_TRANSITIONS] == expected
    assert found[rules.BATCH_PLAYBOOK] == "実施を確認"


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("未着手", True),
        ("起動済み（run-01、出力: /tmp/review-adoption.out）", True),
        ("確定: 採用率80%", False),
        ("確定: 結果なし（2回起動し600秒で出力なし）", False),
        ("不明", None),
        ("完了", None),
    ],
)
def test_start_reads_aggregate_status_from_the_shared_definition(tmp_path, status, expected):
    manifest = tmp_path / "batch.json"
    session_review.write(manifest, {"run_id": _RUN, "status": "running", "targets": [], "prepared": []})
    labels = "".join(f"- {label}: {status}\n" for label in rules.AGGREGATES.values())
    session_review.batch_analysis_path(manifest).write_text("## 横断の集計\n\n" + labels, encoding="utf-8")
    log = tmp_path / _LOG
    log.touch()
    attempt = observation.start(manifest, log)
    assert all(attempt.expected[command] is expected for command in rules.AGGREGATES)


def test_every_defined_aggregate_status_is_classified() -> None:
    for state, (expected, _meaning) in rules.AGGREGATE_STATES.items():
        assert rules.aggregate_expected(state) is expected
        assert rules.aggregate_expected(f"{state}（補足）") is expected
