import json
import os
import pathlib

import filelock
import pytest
import session_review_state
from agent_toolkit._atk.wi import uwi_thread
from agent_toolkit._common import display_time, session_registry, session_review, session_review_analysis

pytestmark = pytest.mark.usefixtures("own_process_tree")


@pytest.mark.parametrize("command", ["show", "prepare-analysis"])
def test_recovery_names_the_failed_command(tmp_path, monkeypatch, capsys, command):
    monkeypatch.setenv(session_review.BATCH_ENV, str(tmp_path / "missing.json"))
    args = [command, "--target", "invalid", "one"] if command == "show" else [command]
    assert session_review_state.main(args) == 2
    diagnostic = capsys.readouterr().err
    assert command in diagnostic
    assert "--prepared" not in diagnostic


@pytest.mark.parametrize("condition", ["empty", "unconfirmed", "completed", "resolved", "running", "failed"])
def test_finish_validates_batch_without_committing_targets(tmp_path, monkeypatch, capsys, condition):
    session_review.record({"hook_event_name": "SessionStart", "session_id": "one"}, host="codex")
    target = session_review.pending()[0]
    path = tmp_path / "batch.json"
    writer = session_review.BatchWriter(path)
    writer.create({"run_id": "batch", "targets": [target], "prepared": []})
    if condition != "empty":
        writer.prepare({"unconfirmed_scope": condition == "unconfirmed"})
    if condition == "failed":
        writer.fail("failure", "中断した")
    elif condition in {"completed", "resolved"}:
        value = session_review.read(path)
        value["status"] = condition
        session_review.write(path, value)
    analysis = session_review_analysis.ensure(writer)
    analysis.write_text(analysis.read_text(encoding="utf-8").replace(" | 未着手 | ", " | 完了 | "), encoding="utf-8")
    before = path.read_bytes()
    monkeypatch.setenv(session_review.BATCH_ENV, str(path))
    monkeypatch.setattr(session_review_state.add_reports, "check_run_report_sync", lambda *args, **kwargs: None)
    succeeded = condition in {"running", "failed"}
    assert session_review_state.main(["finish"]) == (0 if succeeded else 2)
    assert session_review.pending() == [target]
    if succeeded:
        assert session_review.read(path)["analysis_succeeded"] is True
        assert session_review.read(path)["status"] == condition
    elif condition in {"completed", "resolved"}:
        assert path.read_bytes() == before
        assert "保存済みの実行記録で確定結果を確認する" in capsys.readouterr().err
    else:
        assert "準備と分析が終わってから" in capsys.readouterr().err


def test_failure_report_does_not_mark_new_generation(tmp_path: pathlib.Path) -> None:
    payload = {"hook_event_name": "SessionStart", "session_id": "one"}
    session_review.record(payload, host="codex")
    old = session_review.pending()[0]
    writer = session_review.BatchWriter(tmp_path / "batch.json")
    writer.create({"run_id": "batch", "targets": [old], "prepared": []})
    writer.fail("failure", "中断した")
    session_review.record(payload, host="codex")
    current = session_review.pending()[0]
    assert current["generation"] != old["generation"]
    writer.report_failure(synced=False)
    assert session_review.pending() == [current]
    assert session_review.read(writer.path)["report_synced"] is False


@pytest.mark.parametrize("status", ["failed", "unknown"])
def test_finish_rejects_invalid_saved_state(tmp_path, monkeypatch, status):
    path = tmp_path / "invalid.json"
    session_review.write(path, {"run_id": "invalid", "status": status, "targets": [], "prepared": [{}]})
    before = path.read_bytes()
    monkeypatch.setenv(session_review.BATCH_ENV, str(path))
    assert session_review_state.main(["finish"]) == 2
    assert path.read_bytes() == before


@pytest.mark.parametrize("analyzed,synced", [(False, True), (True, False)])
def test_batch_commit_requires_analysis_and_report_sync(tmp_path, analyzed, synced):
    session_review.record({"hook_event_name": "SessionStart", "session_id": "one"}, host="codex")
    target = session_review.pending()[0]
    writer = session_review.BatchWriter(tmp_path / "batch.json")
    writer.create({"run_id": "batch", "targets": [target], "prepared": [{}]})
    if analyzed:
        writer.analyze()
    before = writer.path.read_bytes()
    with pytest.raises(ValueError, match="analysis-incomplete|report-unsynced"):
        writer.complete(report_synced=synced)
    assert writer.path.read_bytes() == before
    assert session_review.pending() == [target]
    assert session_review.previous_scope(target) is None


def test_finish_outside_batch_points_to_batch_invocation(monkeypatch, capsys):
    monkeypatch.delenv(session_review.BATCH_ENV, raising=False)
    assert session_review_state.main(["finish"]) == 2
    message = capsys.readouterr().err
    assert "atk run-skill agent-toolkit:review-session --args batch" in message
    assert "再実行" not in message


@pytest.mark.parametrize("error", [OSError("read failed"), filelock.Timeout("report.lock")])
def test_finish_report_read_failure_points_to_access_recovery(tmp_path, monkeypatch, capsys, error):
    writer = session_review.BatchWriter(tmp_path / "batch.json")
    writer.create({"run_id": "batch", "targets": [], "prepared": [{}]})
    session_review_analysis.ensure(writer)
    monkeypatch.setenv(session_review.BATCH_ENV, str(writer.path))

    def check(*args, **kwargs):
        raise error

    monkeypatch.setattr(session_review_state.add_reports, "check_run_report_sync", check)
    assert session_review_state.main(["finish"]) == 2
    message = capsys.readouterr().err
    assert type(error).__name__ in message
    assert "読み取り権限とロックの保持状況" in message
    assert not writer.load().analysis_succeeded


@pytest.mark.parametrize("missing", ["file", "row", "status"])
def test_finish_requires_the_analysis_record_and_completed_rows(tmp_path, monkeypatch, capsys, missing):
    session_review.record({"hook_event_name": "SessionStart", "session_id": "one"}, host="codex")
    writer = session_review.BatchWriter(tmp_path / "batch.json")
    writer.create({"run_id": "batch", "targets": session_review.pending(), "prepared": []})
    writer.prepare({"host": "codex", "session_id": "one", "partial_analysis": True, "unconfirmed_scope": ["欠測"]})
    monkeypatch.setenv(session_review.BATCH_ENV, str(writer.path))
    monkeypatch.setattr(session_review_state.add_reports, "check_run_report_sync", lambda *args, **kwargs: None)
    if missing != "file":
        analysis = session_review_analysis.ensure(writer)
        if missing == "row":
            text = analysis.read_text(encoding="utf-8")
            analysis.write_text(
                "\n".join(line for line in text.splitlines() if not line.startswith("| one |")), encoding="utf-8"
            )
    assert session_review_state.main(["finish"]) == 1
    assert not writer.load().analysis_succeeded
    assert ("prepare-analysis" if missing == "file" else "one") in capsys.readouterr().err
    assert session_review_state.main(["prepare-analysis"]) == 0


def test_analysis_template_preserves_existing_conclusions(tmp_path):
    session_review.record({"hook_event_name": "SessionStart", "session_id": "one"}, host="codex")
    writer = session_review.BatchWriter(tmp_path / "batch.json")
    writer.create({"run_id": "old-batch", "targets": session_review.pending(), "prepared": []})
    writer.prepare(
        {"host": "codex", "session_id": "one", "conversation_path": "/bundle/conversation", "partial_analysis": True}
    )
    path = session_review_analysis.ensure(writer)
    template = path.read_text(encoding="utf-8")
    assert "| one | 未着手 | /bundle/conversation | なし | なし | なし | true |" in template
    assert "## 横断の集計" in template
    saved = template.replace(" | 未着手 | ", " | 完了 | ").replace("採否集計: 未着手", "採否集計: 保存の値")
    path.write_text(saved, encoding="utf-8")
    assert session_review_analysis.ensure(writer) == path
    assert path.read_text(encoding="utf-8") == saved
    assert not session_review_analysis.unfinished(writer.path, writer.load())


def test_finish_distinguishes_same_session_id_in_two_hosts(tmp_path, monkeypatch, capsys):
    for host in ("claude", "codex"):
        assert session_review.record(
            {"hook_event_name": "SessionStart", "session_id": "same", "transcript_path": str(tmp_path / "same.jsonl")},
            host=host,
        )
    writer = session_review.BatchWriter(tmp_path / "batch.json")
    writer.create(
        {
            "run_id": "batch",
            "targets": session_review.pending(),
            "started_at": "2026-11-27T00:00:00Z",
            "target_repo": "github.com/example/repo",
            "prepared": [{"host": "codex", "session_id": "same", "partial_analysis": True}],
        }
    )
    monkeypatch.setenv(session_review.BATCH_ENV, str(writer.path))
    monkeypatch.setattr(session_review_state.add_reports, "check_run_report_sync", lambda *args, **kwargs: None)
    path = session_review_analysis.ensure(writer)
    text = path.read_text(encoding="utf-8")
    assert f"- 開始時刻: {display_time.format_display_iso('2026-11-27T00:00:00Z')}" in text
    assert "- 報告先: github.com/example/repo" in text
    text = text.replace("| claude:same | 未着手 |", "| claude:same | 完了 |")
    path.write_text(text, encoding="utf-8")
    assert session_review_state.main(["finish"]) == 1
    error = capsys.readouterr().err
    assert "codex:same" in error and "claude:same" not in error
    path.write_text(text.replace("| codex:same | 未着手 |", "| codex:same | 完了 |"), encoding="utf-8")
    assert session_review_state.main(["finish"]) == 0
    assert writer.load().analysis_succeeded


def test_show_target_avoids_running_batch_without_waiting(capsys, monkeypatch):
    monkeypatch.setattr(session_review_state.config, "resolve_mutable_setting", lambda _key: "true")
    session_review.record({"hook_event_name": "SessionStart", "session_id": "mine"}, host="codex")
    root = session_review.directory()
    runs = root / "runs"
    runs.mkdir()
    writer = session_review.BatchWriter(runs / "batch.json")
    writer.create({"run_id": "batch", "targets": session_review.pending()})

    def status(host, session_id):
        assert session_review_state.main(["show", "--target", host, session_id]) == 0
        return json.loads(capsys.readouterr().out)

    assert status("codex", "mine")["status"] == "available"
    writer.pause_for_usage_limit(9999999999.0, 3)
    assert status("codex", "mine")["status"] == "batch"
    monkeypatch.setattr(session_review_state.config, "resolve_mutable_setting", lambda _key: "false")
    assert status("codex", "mine")["status"] == "available"
    monkeypatch.setattr(session_review_state.config, "resolve_mutable_setting", lambda _key: "true")
    writer.resume_usage_limited()
    executor = session_registry.ProcessIdentity.of(os.getpid())
    assert executor is not None
    writer.attach(executor)
    assert status("codex", "mine") == {"status": "batch", "batch_run_id": "batch", "processed_scope": None}
    assert status("claude", "mine")["status"] == "available"
    with filelock.FileLock(root / "batch.lock"):
        assert status("codex", "mine")["status"] == "batch-busy"
    writer.fail("failure", "実行できない")
    assert status("codex", "mine")["status"] == "available"
    writer.report_failure(synced=False)
    assert status("codex", "mine")["status"] == "batch"


def test_finish_requires_a_prepared_quality_report_to_be_persisted(tmp_path, monkeypatch, capsys):
    writer = session_review.BatchWriter(tmp_path / "batch.json")
    writer.create({"run_id": "batch", "targets": [], "prepared": [{}]})
    writer.record_report_step("quality-prepared", {"notes_revision": "a" * 40})
    session_review_analysis.ensure(writer)
    monkeypatch.setenv(session_review.BATCH_ENV, str(writer.path))
    monkeypatch.setattr(session_review_state.add_reports, "check_run_report_sync", lambda *args, **kwargs: None)
    committed = False

    def quality_report(_notes, batch, revision):
        assert batch == "batch"
        assert revision == "a" * 40
        return committed

    monkeypatch.setattr(session_review_state.review_quality_sources, "committed_report", quality_report)
    assert session_review_state.main(["finish"]) == 1
    assert not writer.load().analysis_succeeded
    assert "品質判定の添付がコミットされていない" in capsys.readouterr().err
    committed = True
    assert session_review_state.main(["finish"]) == 0
    assert writer.load().analysis_succeeded


def test_prepare_analysis_uwi_window_advances_only_on_completed_batch(tmp_path, monkeypatch):
    notes = tmp_path / "notes"
    uwi_path = notes / "2026" / "12" / "20261227-100000-001.md"
    uwi_path.parent.mkdir(parents=True)
    choice = (uwi_thread.Choice("進める"),)

    def write_uwi(posts: tuple[uwi_thread.Post, ...]) -> None:
        thread = uwi_thread.Thread(title="確認", posts=posts)
        uwi_path.write_text(
            "---\ntype: uwi\nstate: adopted\ntarget_repo: github.com/example/repo\nsubmitter_session: sess-a\n---\n"
            + thread.render(),
            encoding="utf-8",
        )

    base_posts = (
        uwi_thread.Post(id="p1", author="agent", kind="question", at="2026-12-27T09:00:00+09:00", question="Q", choices=choice),
        uwi_thread.Post(id="p2", author="user", kind="answer", at="2026-12-27T09:10:00+09:00", body="A1"),
        uwi_thread.Post(id="p3", author="user", kind="answer", at="2026-12-27T09:20:00+09:00", body="A2"),
    )
    write_uwi(base_posts)

    runs = session_review.directory() / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    first = session_review.BatchWriter(runs / "run-1.json")
    first.create(
        {
            "run_id": "run-1",
            "targets": [],
            "prepared": [],
            "report_notes": str(notes),
            "started_at": "2026-12-27T10:00:00+09:00",
        }
    )
    first.resolve()

    second = session_review.BatchWriter(runs / "run-2.json")
    second.create(
        {
            "run_id": "run-2",
            "targets": [],
            "prepared": [{}],
            "report_notes": str(notes),
            "started_at": "2026-12-27T11:00:00+09:00",
        }
    )
    monkeypatch.setenv(session_review.BATCH_ENV, str(second.path))
    assert session_review_state.main(["prepare-analysis"]) == 0
    assert "20261227-100000-001.md" in session_review.batch_analysis_path(second.path).read_text(encoding="utf-8")
    second.analyze()

    third = session_review.BatchWriter(runs / "run-3.json")
    third.create(
        {
            "run_id": "run-3",
            "targets": [],
            "prepared": [],
            "report_notes": str(notes),
            "started_at": "2026-12-27T12:00:00+09:00",
        }
    )
    monkeypatch.setenv(session_review.BATCH_ENV, str(third.path))
    assert session_review_state.main(["prepare-analysis"]) == 0
    assert "20261227-100000-001.md" not in session_review.batch_analysis_path(third.path).read_text(encoding="utf-8")

    write_uwi(
        (
            *base_posts,
            uwi_thread.Post(id="p4", author="user", kind="answer", at="2026-12-27T12:30:00+09:00", body="A3"),
        )
    )
    fourth = session_review.BatchWriter(runs / "run-4.json")
    fourth.create(
        {
            "run_id": "run-4",
            "targets": [],
            "prepared": [],
            "report_notes": str(notes),
            "started_at": "2026-12-27T13:00:00+09:00",
        }
    )
    monkeypatch.setenv(session_review.BATCH_ENV, str(fourth.path))
    assert session_review_state.main(["prepare-analysis"]) == 0
    assert "20261227-100000-001.md" in session_review.batch_analysis_path(fourth.path).read_text(encoding="utf-8")


def test_prepare_analysis_includes_uwi_when_second_session_arrives_in_later_batch(tmp_path, monkeypatch):
    notes = tmp_path / "notes"
    uwi_path = notes / "2026" / "12" / "20261227-100000-009.md"
    uwi_path.parent.mkdir(parents=True)
    choice = (uwi_thread.Choice("進める"),)
    thread = uwi_thread.Thread(
        title="遅延セッション確認",
        posts=(
            uwi_thread.Post(
                id="p1", author="agent", kind="question", at="2026-12-27T09:50:00+09:00", question="Q", choices=choice
            ),
            uwi_thread.Post(id="p2", author="user", kind="answer", at="2026-12-27T10:00:00+09:00", body="進める"),
            uwi_thread.Post(id="p3", author="agent", kind="closing", at="2026-12-27T10:05:00+09:00", body="完了"),
        ),
    )
    uwi_path.write_text(
        "---\ntype: uwi\nstate: adopted\ntarget_repo: github.com/example/repo\nsubmitter_session: sess-a\n---\n"
        + thread.render(),
        encoding="utf-8",
    )

    runs = session_review.directory() / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    b1 = session_review.BatchWriter(runs / "b1.json")
    b1.create(
        {
            "run_id": "b1",
            "targets": [],
            "prepared": [{"session_id": "sess-a", "touched_wis": []}],
            "report_notes": str(notes),
            "started_at": "2026-12-27T10:30:00+09:00",
        }
    )
    monkeypatch.setenv(session_review.BATCH_ENV, str(b1.path))
    assert session_review_state.main(["prepare-analysis"]) == 0
    assert "20261227-100000-009.md" not in session_review.batch_analysis_path(b1.path).read_text(encoding="utf-8")
    b1.analyze()

    b2 = session_review.BatchWriter(runs / "b2.json")
    b2.create(
        {
            "run_id": "b2",
            "targets": [],
            "prepared": [{"session_id": "sess-b", "touched_wis": ["20261227-100000-009.md"]}],
            "report_notes": str(notes),
            "started_at": "2026-12-27T16:30:00+09:00",
        }
    )
    b2.resolve()

    b2_retry = session_review.BatchWriter(runs / "b2-retry.json")
    b2_retry.create(
        {
            "run_id": "b2-retry",
            "targets": [],
            "prepared": [{"session_id": "sess-b", "touched_wis": ["20261227-100000-009.md"]}],
            "report_notes": str(notes),
            "started_at": "2026-12-27T17:00:00+09:00",
        }
    )
    monkeypatch.setenv(session_review.BATCH_ENV, str(b2_retry.path))
    assert session_review_state.main(["prepare-analysis"]) == 0
    assert "20261227-100000-009.md" in session_review.batch_analysis_path(b2_retry.path).read_text(encoding="utf-8")
    b2_retry.analyze()

    b3 = session_review.BatchWriter(runs / "b3.json")
    b3_bundle = tmp_path / "b3-work" / "bundle"
    b3_bundle.mkdir(parents=True)
    (b3_bundle / "candidates.jsonl").write_text(json.dumps({"wi_file": "20261227-100000-009.md"}) + "\n", encoding="utf-8")
    b3.create(
        {
            "run_id": "b3",
            "targets": [],
            "prepared": [
                {
                    "session_id": "sess-a",
                    "touched_wis": [],
                    "candidates_path": str(tmp_path / "b3-work" / "candidates.md"),
                }
            ],
            "report_notes": str(notes),
            "started_at": "2026-12-27T22:30:00+09:00",
        }
    )
    monkeypatch.setenv(session_review.BATCH_ENV, str(b3.path))
    assert session_review_state.main(["prepare-analysis"]) == 0
    assert "20261227-100000-009.md" not in session_review.batch_analysis_path(b3.path).read_text(encoding="utf-8")
