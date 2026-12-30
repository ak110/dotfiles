import datetime
import io
import json
import os
import pathlib
import sys

import filelock
import pytest

from agent_toolkit import atk, hook
from agent_toolkit._atk import (
    run_skill,
    run_skill_batch,
    run_skill_batch_failures,
    run_skill_batch_targets,
    run_skill_weekly,
    weekly_schedule,
)
from agent_toolkit._common import (
    mcp_environment,
    private_notes,
    session_activity,
    session_review,
    session_state,
)
from agent_toolkit._common.process_identity import ProcessIdentity
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.review_batch_support import automatic_launch, capture_batch_launches
from agent_toolkit._testing.review_batch_support import hosted_review as hosted_review
from agent_toolkit._testing.review_batch_support import observed_week as observed_week

pytestmark = pytest.mark.usefixtures("own_process_tree")


@pytest.mark.parametrize("event", ["SessionStart", "SessionEnd"])
@pytest.mark.parametrize("reason", [None, "meta-child", "consultation", "disabled"])
@pytest.mark.usefixtures("hosted_review")
def test_public_hook_launches_initial_meta_only_when_allowed(monkeypatch, event, reason):
    monkeypatch.setattr(session_activity, "living_root_session_ids", frozenset)
    if reason == "meta-child":
        monkeypatch.setenv(
            mcp_environment.SESSION_START_INPUT_ENV, json.dumps({"skill": "agent-toolkit:review-session", "arguments": "meta"})
        )
    elif reason == "disabled":
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_SESSION_REVIEW_AUTO_START", "false")
    elif reason == "consultation":
        session_state.update_state("open", lambda state: {**state, "add_awi_skill_invoked": True})
        monkeypatch.setattr(session_activity, "living_root_session_ids", lambda: frozenset({"open"}))
    calls = capture_batch_launches(monkeypatch, mode="meta")
    payload = {"hook_event_name": event, "source": "startup", "session_id": "meta-case"}
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode())))
    assert hook.main(["rules_context" if event == "SessionStart" else "session_end_cleanup"]) == 0
    assert len(calls) == int(reason is None)


@pytest.mark.parametrize(
    "state,launched",
    [("起動中", 1), ("起動の途中のフック", 1), ("別の作業が起動中", 2), ("受付の前に終了", 2), ("受付の後", 2)],
)
@pytest.mark.usefixtures("hosted_review")
def test_sessions_started_together_launch_review_once(monkeypatch, state, launched):
    monkeypatch.setattr(session_activity, "living_root_session_ids", frozenset)
    calls = capture_batch_launches(monkeypatch, mode="meta")
    payload = {"hook_event_name": "SessionEnd", "session_id": "together"}

    def finish_session() -> None:
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode())))
        assert hook.main(["session_end_cleanup"]) == 0

    finish_session()
    alive = ProcessIdentity.of(os.getpid())
    assert alive is not None
    path = next((session_review.directory() / "launches").glob("*.json"))
    value = {**session_review.read(path), "exited": False, "process": alive.payload()}
    changes = {
        "起動中": {},
        "起動の途中のフック": {"process": None, "owner": alive.payload()},
        "別の作業が起動中": {"mode": "batch"},
        "受付の前に終了": {"process": {**alive.payload(), "create_time": 1.0, "start_id": "ended"}},
        "受付の後": {"status": "accepted", "manifest_path": "/runs/finished.json"},
    }
    session_review.write(path, {**value, **changes[state]})
    finish_session()
    assert len(calls) == launched


@pytest.mark.parametrize("with_legacy_reports", [False, True])
def test_public_meta_cli_selects_report_target_before_running(monkeypatch, tmp_path, with_legacy_reports, capsys):
    notes = private_notes.default_private_notes()
    now = datetime.datetime.now(datetime.UTC)
    samples = [
        (1, "github.com/test/current", "session-review", ""),
        (3, "github.com/test/current", "run-skill", "## ユーザーコメント\n\n同じ不具合が再発した。\n"),
        (2, "github.com/test/other", "add-awi-by-user", ""),
        (4, "github.com/test/other", "run-skill", ""),
        (8, "github.com/test/other", "session-review", ""),
        (9, "github.com/test/other", "session-review", ""),
    ]
    for elapsed, target, source, body in samples:
        inserted = now - datetime.timedelta(days=elapsed)
        path = notes / inserted.strftime("%Y/%m/%Y%m%d-%H%M%S-001.md")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\ntype: awi\nsource: {source}\ntarget_repo: {target}\n---\n{body}", encoding="utf-8")
    if with_legacy_reports:
        inserted = now - datetime.timedelta(days=1)
        for index in range(2, 4):
            path = notes / inserted.strftime(f"%Y/%m/%Y%m%d-%H%M%S-{index:03d}.md")
            path.write_text(
                "---\ntype: uwi\nrun_skill_report: true\nscope: agent-toolkit:session-review-batch\n"
                "target_repo: github.com/test/other\n---\n",
                encoding="utf-8",
            )
    calls = []

    def execute(args):
        calls.append((args.target_repo, pathlib.Path(args.work_dir)))
        return 0

    monkeypatch.setattr(run_skill, "_dispatch_once", execute)
    cwd_option = "--work-dir" if with_legacy_reports else "--target-repo"
    argv = ["run-skill", cwd_option, str(tmp_path), "--args", "meta", "agent-toolkit:review-session"]
    batch_lock = session_review.directory() / "batch.lock"
    batch_lock.parent.mkdir(parents=True, exist_ok=True)
    with filelock.FileLock(str(batch_lock)), pytest.raises(SystemExit) as result:
        atk.main(argv)
    assert result.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.startswith("同じOSアカウントで振り返りのbatchかmetaが実行中")
    assert not calls
    with pytest.raises(SystemExit) as result:
        atk.main(argv)
    assert result.value.code == 0
    expected = "other" if with_legacy_reports else "current"
    assert calls == [(f"github.com/test/{expected}", tmp_path.resolve())]


@pytest.mark.parametrize(
    ("option", "work_dir"),
    [
        (None, None),
        ("--work-dir", "missing"),
        ("--work-dir", "relative"),
        ("--work-dir", "file"),
        ("--work-dir", "~atk-no-such-user-5d2f8b614ac74"),
        ("--target-repo", "~atk-no-such-user-5d2f8b614ac74"),
    ],
)
def test_manual_meta_with_invalid_work_dir_leaves_auto_due(monkeypatch, tmp_path, option, work_dir, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    monkeypatch.setattr(run_skill, "_dispatch_once", lambda _args: pytest.fail("起動してはならない"))
    argv = ["run-skill", "--args", "meta", "agent-toolkit:review-session"]
    if work_dir == "file":
        (tmp_path / work_dir).touch()
    if work_dir == "relative":
        (tmp_path / work_dir).mkdir()
    if work_dir and work_dir.startswith("~"):
        (tmp_path / work_dir).mkdir()
    if work_dir is not None:
        argv += [option, work_dir if work_dir == "relative" or work_dir.startswith("~") else str(tmp_path / work_dir)]
    with pytest.raises(SystemExit) as result:
        atk.main(argv)
    assert result.value.code == 2
    assert "次の操作" in capsys.readouterr().err
    assert not (weekly_schedule.record_path("meta")).exists()


def test_meta_failure_keeps_auto_suppressed_after_interval(monkeypatch, tmp_path):
    monkeypatch.setattr(session_activity, "living_root_session_ids", frozenset)
    saved = []

    def save_failure(key, message):
        saved.append((key, message()))
        return True

    monkeypatch.setattr(run_skill_batch_failures, "save_failure_report", save_failure)

    def execute(args):
        args.log_path = tmp_path / "meta-run.log"
        args.log_path.write_text("失敗した段階のログ", encoding="utf-8")
        return 3

    monkeypatch.setattr(run_skill, "_dispatch_once", execute)
    with pytest.raises(SystemExit) as result:
        atk.main(["run-skill", "--target-repo", str(tmp_path), "--args", "meta", "agent-toolkit:review-session"])
    assert result.value.code == 3
    assert len(saved) == 1
    key, report = saved[0]
    assert "review-session meta" in report
    assert "失敗した段階のログ" in report and "execution-3" in report
    assert str(tmp_path) not in report and "meta-run.log" not in report
    record = session_review.read(weekly_schedule.record_path("meta"))
    assert record["failure_key"] == key
    assert "completed" not in record
    now = datetime.datetime.fromisoformat(record["started_at"]).timestamp() + 7 * 86400

    def failure_entry(queried, states):
        assert queried == key
        return (tmp_path / "failure.md", {}) if "inbox" in states else None

    monkeypatch.setattr(run_skill_batch_failures, "failure_entry", failure_entry)
    assert not run_skill_weekly.weekly_auto_start_due("meta", now=now)
    assert session_review.auto_start_due(now=now)


def test_auto_meta_uses_registered_worktree_from_repository_url(monkeypatch, tmp_path):
    automatic_launch(monkeypatch, "a" * 32)
    monkeypatch.setattr(session_activity, "living_root_session_ids", frozenset)
    monkeypatch.setattr(run_skill_batch_failures, "plugin_repository", lambda: "https://github.com/test/package")
    monkeypatch.setattr(
        run_skill_weekly.config_settings,
        "repository_settings",
        lambda **_args: {"github.com/test/package": {"path": str(tmp_path)}},
    )
    locations = []

    def dispatch(args):
        locations.append(args.work_dir)
        return 0

    monkeypatch.setattr(run_skill, "_dispatch_once", dispatch)
    with pytest.raises(SystemExit) as result:
        atk.main(["run-skill", "--args", "meta", "agent-toolkit:review-session"])
    assert result.value.code == 0
    assert locations == [str(tmp_path)]


@pytest.mark.parametrize("registration", ["登録なし", "pathなし", "pathが実在しない"])
@pytest.mark.parametrize("available", ["plugin", "notes", None])
def test_auto_meta_without_usable_registration_uses_available_worktree(monkeypatch, tmp_path, registration, available):
    automatic_launch(monkeypatch, "a" * 32)
    monkeypatch.setattr(session_activity, "living_root_session_ids", frozenset)
    monkeypatch.setattr(run_skill_batch_failures, "plugin_repository", lambda: "https://github.com/test/package")
    settings = {
        "登録なし": {},
        "pathなし": {"github.com/test/package": {}},
        "pathが実在しない": {"github.com/test/package": {"path": str(tmp_path / "missing")}},
    }[registration]
    monkeypatch.setattr(run_skill_weekly.config_settings, "repository_settings", lambda **_args: settings)
    locations = {"plugin": tmp_path / "plugin", "notes": tmp_path / "notes"}
    for name, path in locations.items():
        if name == available:
            git_repository.init_repository(path)
        else:
            path.mkdir()
    monkeypatch.setattr(run_skill_batch_failures, "PLUGIN_ROOT", locations["plugin"])
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(locations["notes"]))
    started = []
    monkeypatch.setattr(run_skill, "_dispatch_once", lambda args: started.append(pathlib.Path(args.work_dir)) or 0)
    reports = []
    monkeypatch.setattr(
        run_skill_batch_failures, "save_failure_report", lambda _key, message: reports.append(message()) or True
    )

    with pytest.raises(SystemExit) as result:
        atk.main(["run-skill", "--args", "meta", "agent-toolkit:review-session"])

    if available is not None:
        assert result.value.code == 0
        assert started == [locations[available].resolve()]
        assert not reports
        return
    assert result.value.code == 1
    assert not started
    assert len(reports) == 1
    assert "worktree-1" in reports[0] and "実行ログは未作成" in reports[0]
    assert "Git作業ツリーを `atk config repos` で登録する:" in reports[0]


def test_auto_meta_queue_failure_records_diagnostic_and_no_log(monkeypatch, tmp_path):
    automatic_launch(monkeypatch, "a" * 32)
    monkeypatch.setattr(session_activity, "living_root_session_ids", frozenset)
    monkeypatch.setattr(run_skill_batch_failures, "plugin_repository", lambda: "https://github.com/test/package")
    monkeypatch.setattr(
        run_skill_weekly.config_settings,
        "repository_settings",
        lambda **_args: {"github.com/test/package": {"path": str(tmp_path)}},
    )

    def fail_queue(**_kwargs):
        raise ValueError(f"キューを読み取れない: '{tmp_path / 'private notes' / 'entry.md'}' password=test-only")

    monkeypatch.setattr(run_skill_batch_targets, "meta_report_target", fail_queue)
    monkeypatch.setattr(run_skill, "_dispatch_once", lambda _args: pytest.fail("モデルを起動してはならない"))
    reports = []

    def save_failure(_key, message):
        reports.append(message())
        return True

    monkeypatch.setattr(run_skill_batch_failures, "save_failure_report", save_failure)
    with pytest.raises(SystemExit) as result:
        atk.main(["run-skill", "--args", "meta", "agent-toolkit:review-session"])
    assert result.value.code == 1
    assert len(reports) == 1
    assert all(value in reports[0] for value in ("queue-1", "キューを読み取れない", "実行ログは未作成"))
    assert str(tmp_path) not in reports[0] and "test-only" not in reports[0]


def test_meta_failed_report_save_explains_next_action(monkeypatch, tmp_path, caplog):
    def fail_save(*_args, **_kwargs):
        raise OSError("保存先を開けない")

    monkeypatch.setattr(run_skill, "_dispatch_once", lambda _args: 3)
    monkeypatch.setattr(run_skill_batch.add, "add_entries", fail_save)
    with pytest.raises(SystemExit) as result:
        atk.main(["run-skill", "--target-repo", str(tmp_path), "--args", "meta", "agent-toolkit:review-session"])
    assert result.value.code == 3
    assert "WI保存先を直してから次回の起動で再試行する" in caplog.text
    assert session_review.read(weekly_schedule.record_path("meta"))["report_synced"] is False


@pytest.mark.parametrize("manual", [False, True])
def test_meta_retries_unsynced_failure_report_without_rerunning(monkeypatch, manual):
    start = weekly_schedule.record_path("meta")
    elapsed = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=8)
    session_review.write(
        start,
        {
            "started_at": elapsed.isoformat(),
            "failure_key": "previous",
            "failure_stage": "execution-3",
            "exit_code": 3,
            "report_synced": False,
        },
    )
    monkeypatch.setattr(session_activity, "living_root_session_ids", frozenset)
    if not manual:
        automatic_launch(monkeypatch, "a" * 32)
    saved = []

    def save_failure(key, _message):
        saved.append(key)
        return not manual

    monkeypatch.setattr(run_skill_batch_failures, "save_failure_report", save_failure)
    monkeypatch.setattr(run_skill, "_dispatch_once", lambda _args: pytest.fail("起動してはならない"))
    with pytest.raises(SystemExit) as result:
        atk.main(["run-skill", "--args", "meta", "agent-toolkit:review-session"])
    assert result.value.code == int(manual)
    assert saved == ["previous"]
    assert session_review.read(start)["report_synced"] is not manual


def test_meta_resaves_original_evidence_after_version_and_log_change(monkeypatch, tmp_path):
    monkeypatch.setattr(session_activity, "living_root_session_ids", frozenset)
    version = "0.0.1"
    oid = "a" * 40
    evidence = run_skill_batch.run_skill_batch_evidence
    monkeypatch.setattr(evidence, "plugin_version", lambda _path: version)
    monkeypatch.setattr(evidence, "plugin_source", lambda _path, value: {"version": value, "commit": oid, "source": "Git"})
    report_attempts = []
    log = tmp_path / "log.txt"

    def execute(args):
        args.log_path = log
        args.batch_failure = "save-report: 報告保存に失敗した"
        log.write_text(
            f"スキルへ渡す引数: 会話本文を出さない\n[stderr] 診断: {tmp_path} token=fixture-only "
            f"入力/出力の保存先は{tmp_path}\n"
            '[stdout] {"type":"assistant","message":"普通の会話行"}\n',
            encoding="utf-8",
        )
        return 3

    def save_failure(key, message):
        report_attempts.append((key, message()))
        return len(report_attempts) > 1

    monkeypatch.setattr(run_skill, "_dispatch_once", execute)
    monkeypatch.setattr(run_skill_batch_failures, "save_failure_report", save_failure)
    with pytest.raises(SystemExit) as result:
        atk.main(["run-skill", "--target-repo", str(tmp_path), "--args", "meta", "agent-toolkit:review-session"])
    assert result.value.code == 3
    prior = session_review.read(weekly_schedule.record_path("meta"))
    assert not prior["report_synced"]
    version, oid = "0.0.2", "b" * 40
    log.unlink()
    automatic_launch(monkeypatch, "a" * 32)
    monkeypatch.setattr(run_skill, "_dispatch_once", lambda _args: pytest.fail("未同期分の保存で再実行してはならない"))
    with pytest.raises(SystemExit) as result:
        atk.main(["run-skill", "--args", "meta", "agent-toolkit:review-session"])
    assert result.value.code == 0
    assert len(report_attempts) == 2 and report_attempts[0] == report_attempts[1]
    report = report_attempts[0][1]
    for value in ("0.0.1", "a" * 40, "報告保存に失敗した", "診断: <ローカルパス>", "入力/出力の保存先は<ローカルパス>"):
        assert value in report
    for value in ("0.0.2", "b" * 40, str(tmp_path), "fixture-only", "普通の会話行", "会話本文を出さない"):
        assert value not in report
    assert session_review.read(weekly_schedule.record_path("meta")) == {**prior, "report_synced": True}
