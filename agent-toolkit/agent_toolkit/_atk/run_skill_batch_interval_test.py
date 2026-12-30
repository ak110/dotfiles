import argparse
import datetime
import io
import json
import os
import pathlib
import sys
import time
import types

import filelock
import pytest

from agent_toolkit import atk, hook
from agent_toolkit._atk import (
    managed_temp,
    run_script,
    run_skill,
    run_skill_batch,
    run_skill_batch_failures,
    run_skill_batch_targets,
    run_skill_weekly,
    weekly_account,
    weekly_schedule,
)
from agent_toolkit._atk.loop import periodic_commands
from agent_toolkit._atk.wi import add
from agent_toolkit._common import (
    diagnostic_process,
    loop_cgroup,
    mcp_environment,
    module_launch,
    private_notes,
    session_activity,
    session_review,
    session_review_lines,
    session_state,
    state_paths,
    windows_job,
)
from agent_toolkit._common.process_identity import ProcessIdentity
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.run_skill_support import prepare_and_record_batch_analysis

pytestmark = pytest.mark.usefixtures("own_process_tree")


@pytest.fixture(autouse=True)
def observed_week(monkeypatch):
    monkeypatch.setattr(
        weekly_schedule, "latest_scheduled_slot", lambda now: weekly_schedule.slot_start(weekly_schedule.latest_slot(now))
    )
    monkeypatch.setattr(weekly_account, "confirm_current_account", lambda: True)
    swept = state_paths.state_dir() / "sweeps" / "session-end.json"
    swept.parent.mkdir(parents=True, exist_ok=True)
    now = time.time()
    swept.write_text(json.dumps({"started": now, "finished": True, "unfinished_since": now, "error": ""}), encoding="utf-8")


@pytest.fixture
def hosted_review(monkeypatch: pytest.MonkeyPatch) -> None:
    identity = ProcessIdentity.of(os.getpid())
    assert identity is not None

    def host_process() -> session_activity.HostProcess:
        host = "codex" if os.environ.get("CODEX_THREAD_ID") else "claude"
        return session_activity.HostProcess(host, identity)

    monkeypatch.setattr(session_activity, "host_process", host_process)


def _capture_batch_launches(monkeypatch, *, mode="batch"):
    requests = []
    script = pathlib.Path(run_skill.__file__).resolve().parents[1] / "atk.py"
    arguments = ("run-skill", "--args", mode, "agent-toolkit:review-session")
    expected = [sys.executable, str(script), *arguments]

    wrapped = diagnostic_process.command(module_launch.command(script.parents[1], script, *arguments))

    def spawn(argv, **kwargs):
        assert list(argv) == wrapped
        requests.append((expected, kwargs["env"]))
        return types.SimpleNamespace(pid=None)

    monkeypatch.setattr(windows_job, "start_independent_process", spawn)
    if mode == "batch":
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_WEEKLY_META_AUTO_START", "false")
    return requests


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
    calls = _capture_batch_launches(monkeypatch, mode="meta")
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
    calls = _capture_batch_launches(monkeypatch, mode="meta")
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
    _automatic_launch(monkeypatch, "a" * 32)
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
    _automatic_launch(monkeypatch, "a" * 32)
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
    _automatic_launch(monkeypatch, "a" * 32)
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
        _automatic_launch(monkeypatch, "a" * 32)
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
    _automatic_launch(monkeypatch, "a" * 32)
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


def _pending(name, *, batch=False):
    path = session_review.directory() / "pending" / f"claude-{name}.json"

    transcript = session_review.directory() / "test-records" / f"{name}.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text("{}\n", encoding="utf-8")
    session_review.write(
        path,
        {
            "key": path.stem,
            "host": "claude",
            "session_id": name,
            "review_batch": batch,
            "generation": f"{name}-generation",
            "transcript_path": str(transcript),
        },
    )


def _previous(*, legacy, now, elapsed):
    path = session_review.directory() / "runs" / "previous.json"
    value = {"run_id": "previous", "status": "completed", "targets": [], "prepared": []}
    if not legacy:
        value["started_at"] = datetime.datetime.fromtimestamp(now - elapsed, datetime.UTC).isoformat()
    session_review.write(path, value)
    os.utime(path, (now - elapsed if legacy else now, now - elapsed if legacy else now))


@pytest.mark.parametrize("event", ["SessionStart", "SessionEnd"])
@pytest.mark.parametrize("codex", [False, True])
@pytest.mark.usefixtures("hosted_review")
def test_public_hook_defers_open_consultations(tmp_path, monkeypatch, event, codex):
    now = 1793400000.0
    _previous(legacy=False, now=now, elapsed=21601)
    _pending("ordinary")
    living = {"first", "second"}
    for session in living:
        session_state.update_state(session, lambda state: {**state, "add_awi_skill_invoked": True})
    monkeypatch.setattr(session_activity, "living_root_session_ids", lambda **kwargs: frozenset(living))
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("agent_toolkit._atk.wi.repo.resolve_repo_id_or_raise", lambda *a, **k: None)
    if codex:
        monkeypatch.setenv("CODEX_THREAD_ID", "ordinary")
    start_module = "rules_context_codex" if codex else "rules_context"
    calls = _capture_batch_launches(monkeypatch)
    for closing in ("first", "second", None):
        payload = {"hook_event_name": event, "source": "startup", "session_id": "ordinary", "cwd": str(tmp_path)}
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode())))
        assert hook.main([start_module if event == "SessionStart" else "session_end_cleanup"]) == 0
        assert len(calls) == (0 if living else 1)
        assert any(target["session_id"] == "ordinary" for target in session_review.pending())
        if closing is not None:
            living.remove(closing)


@pytest.mark.parametrize("manual", [False, True])
def test_public_cli_rechecks_open_consultation(monkeypatch, manual):
    _pending("ordinary")
    session_state.update_state("consultation", lambda state: {**state, "add_awi_skill_invoked": True})
    monkeypatch.setattr(session_activity, "living_root_session_ids", lambda **kwargs: frozenset({"consultation"}))
    monkeypatch.setattr(session_activity, "review_activity", lambda *args, **kwargs: types.SimpleNamespace(has_activity=False))
    if not manual:
        launch_id = "a" * 32
        monkeypatch.setenv(session_review.LAUNCH_ENV, launch_id)
        session_review.write(session_review.directory() / "launches" / f"{launch_id}.json", {"status": "starting"})

    def prepare(*args, **kwargs):
        raise LookupError("準備まで到達")

    monkeypatch.setattr("agent_toolkit._atk.run_skill_batch._prepare", prepare)
    if manual:
        with pytest.raises(LookupError, match="準備まで到達"):
            atk.main(["run-skill", "--args", "batch", "agent-toolkit:review-session"])
    else:
        with pytest.raises(SystemExit) as result:
            atk.main(["run-skill", "--args", "batch", "agent-toolkit:review-session"])
        assert result.value.code == 0
        assert not list((session_review.directory() / "runs").glob("*.json"))
    assert session_review.pending()


@pytest.mark.parametrize("event", ["SessionStart", "SessionEnd"])
@pytest.mark.parametrize("elapsed", [21599, 21600])
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.usefixtures("hosted_review")
def test_public_hook_checks_six_hour_boundary(tmp_path, monkeypatch, event, elapsed, legacy):
    now = 1793400000.0
    _previous(legacy=legacy, now=now, elapsed=elapsed)
    _pending("ordinary")
    monkeypatch.setattr("time.time", lambda: now)
    calls = _capture_batch_launches(monkeypatch)
    payload = {"hook_event_name": event, "source": "startup", "session_id": "ordinary", "cwd": str(tmp_path)}
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode())))
    monkeypatch.setattr(
        "agent_toolkit._atk.wi.repo.resolve_repo_id_or_raise", lambda *a, **k: "https://github.com/ak110/dotfiles"
    )
    assert hook.main(["rules_context" if event == "SessionStart" else "session_end_cleanup"]) == 0
    assert bool(calls) is (elapsed == 21600)


@pytest.mark.parametrize("process_loop,collected,launched", [(False, None, 0), (True, 21599, 0), (True, 21600, 1)])
@pytest.mark.usefixtures("hosted_review")
def test_public_hook_launches_for_process_loop_lines_without_waiting_conversations(
    tmp_path, monkeypatch, process_loop, collected, launched
):
    now = 1798200000.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr(session_activity, "living_root_session_ids", frozenset)
    if process_loop:
        session_review.write(state_paths.state_dir() / "process-loop" / "supervisor" / "state.json", {"supervisor_id": "s"})
        with session_review_lines.edit() as ledger:
            ledger["collected_at"] = now - collected
    calls = _capture_batch_launches(monkeypatch)
    payload = {"hook_event_name": "SessionEnd", "session_id": "ended", "cwd": str(tmp_path)}
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode())))
    assert hook.main(["session_end_cleanup"]) == 0
    assert not session_review.pending()
    assert len(calls) == launched


@pytest.fixture(name="periodic_context")
def fixture_periodic_context(tmp_path: pathlib.Path) -> periodic_commands.Context:
    return periodic_commands.Context(tmp_path, "supervisor", 0.0, time.time(), tmp_path)


@pytest.mark.parametrize(
    ("case", "launched"),
    [
        ("未評価の行", 1),
        ("収集の時期", 1),
        ("待つ会話", 1),
        ("何もない", 0),
        ("設定で無効", 0),
        ("前回から6時間以内", 0),
        ("バッチの会話だけ", 0),
        ("起動中", 0),
    ],
)
def test_supervisor_starts_batch_without_any_human_conversation(monkeypatch, periodic_context, case, launched):
    now = time.time()
    monkeypatch.setattr(session_activity, "living_root_session_ids", frozenset)
    monkeypatch.setattr(session_activity, "host_process", lambda: None)
    session_review.write(state_paths.state_dir() / "process-loop" / "supervisor" / "state.json", {"supervisor_id": "s"})
    with session_review_lines.edit() as ledger:
        ledger["collected_at"] = now - (21600 if case == "収集の時期" else 0)
        if case not in {"収集の時期", "待つ会話", "何もない", "バッチの会話だけ"}:
            session_review_lines.add(ledger, [session_review_lines.Found("気付いた改善点: 遅い", "a2-worker")], now=now)
    if case in {"待つ会話", "バッチの会話だけ"}:
        _pending("waiting", batch=case == "バッチの会話だけ")
    _previous(legacy=False, now=now, elapsed=21000 if case == "前回から6時間以内" else 21700)
    calls = _capture_batch_launches(monkeypatch)
    if case == "設定で無効":
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_SESSION_REVIEW_AUTO_START", "false")
    if case == "起動中":
        alive = ProcessIdentity.of(os.getpid())
        assert alive is not None
        session_review.write(
            session_review.directory() / "launches" / f"{'b' * 32}.json",
            {"status": "starting", "mode": "batch", "process": alive.payload()},
        )
    assert not periodic_commands.execute("session-review", periodic_context).handoff
    assert len(calls) == launched


def test_supervisor_hands_over_a_failed_start_before_trying_again(monkeypatch, periodic_context):
    monkeypatch.setattr(session_activity, "living_root_session_ids", frozenset)
    _pending("ordinary")
    calls = _capture_batch_launches(monkeypatch)
    assert not periodic_commands.execute("session-review", periodic_context).handoff
    [path] = (session_review.directory() / "launches").glob("*.json")
    failed = periodic_commands.execute("session-review", periodic_context)
    assert failed.handoff and str(path.with_suffix(".log")) in failed.text
    assert len(calls) == 1
    assert not periodic_commands.execute("session-review", periodic_context).handoff
    assert len(calls) == 2


@pytest.mark.parametrize("inside", [True, False])
def test_batch_started_by_the_service_leaves_its_cgroup(monkeypatch, periodic_context, inside):
    monkeypatch.setattr(session_activity, "living_root_session_ids", frozenset)
    monkeypatch.setattr(loop_cgroup, "in_service", lambda _pid: inside)
    _pending("ordinary")
    commands = []

    def spawn(argv, **_kwargs):
        commands.append(tuple(argv))
        return types.SimpleNamespace(pid=None)

    monkeypatch.setattr(windows_job, "start_independent_process", spawn)
    periodic_commands.execute("session-review", periodic_context)
    [command] = commands
    assert (command[: len(loop_cgroup.SCOPE)] == loop_cgroup.SCOPE) is inside


@pytest.mark.parametrize("batch", [True, False])
@pytest.mark.usefixtures("hosted_review")
def test_public_hook_records_batch_without_recursive_launch(tmp_path, monkeypatch, batch):
    if batch:
        monkeypatch.setenv(session_review.BATCH_ENV, "manifest")
    _pending("previous-batch", batch=True)
    calls = _capture_batch_launches(monkeypatch)
    payload = {
        "hook_event_name": "SessionStart",
        "source": "startup",
        "session_id": "current",
        "cwd": str(tmp_path),
        "transcript_path": str(tmp_path / "current.jsonl"),
    }
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode())))
    monkeypatch.setattr(
        "agent_toolkit._atk.wi.repo.resolve_repo_id_or_raise", lambda *a, **k: "https://github.com/ak110/dotfiles"
    )
    assert hook.main(["rules_context"]) == 0
    current = next(item for item in session_review.pending() if item["session_id"] == "current")
    assert current["review_batch"] is batch
    assert bool(calls) is not batch


@pytest.mark.parametrize("manual", [False, True])
def test_public_cli_rechecks_interval_after_lock(monkeypatch, manual):
    now = 1793400000.0
    _previous(legacy=False, now=now, elapsed=21599)
    _pending("ordinary")
    monkeypatch.setattr("time.time", lambda: now)
    if not manual:
        launch_id = "a" * 32
        monkeypatch.setenv(session_review.LAUNCH_ENV, launch_id)
        session_review.write(session_review.directory() / "launches" / f"{launch_id}.json", {"status": "starting"})
    calls = []

    def execute(args, **kwargs):
        del kwargs
        calls.append(args)
        raise LookupError("準備まで到達")

    monkeypatch.setattr(run_skill, "_dispatch_once", execute)
    if manual:
        monkeypatch.setattr(session_activity, "review_activity", lambda *a, **k: types.SimpleNamespace(has_activity=False))
        monkeypatch.setattr("agent_toolkit._atk.run_skill_batch._prepare", execute)
        with pytest.raises(LookupError, match="準備まで到達"):
            atk.main(["run-skill", "--args", "batch", "agent-toolkit:review-session"])
    else:
        with pytest.raises(SystemExit) as result:
            atk.main(["run-skill", "--args", "batch", "agent-toolkit:review-session"])
        assert result.value.code == 0
    assert bool(calls) is manual


@pytest.mark.parametrize("ordinary", ["absent", "inactive", "active", "failure-unreported"])
@pytest.mark.parametrize("manual", [False, True])
def test_public_cli_selects_batch_only_with_other_eligible_targets(monkeypatch, ordinary, manual):
    _pending("batch", batch=True)
    if ordinary != "absent":
        _pending("ordinary")
        if ordinary == "failure-unreported":
            path = session_review.directory() / "pending" / "claude-ordinary.json"
            session_review.write(path, {**session_review.read(path), "failure_unreported": True, "failure_key": "failure"})
    if not manual:
        launch_id = "a" * 32
        monkeypatch.setenv(session_review.LAUNCH_ENV, launch_id)
        session_review.write(session_review.directory() / "launches" / f"{launch_id}.json", {"status": "starting"})

    def activity(ids, **kwargs):
        del kwargs
        return types.SimpleNamespace(has_activity=ordinary == "active" and "ordinary" in ids)

    def prepare(target, **kwargs):
        del kwargs
        raise LookupError(target["session_id"])

    monkeypatch.setattr(session_activity, "review_activity", activity)
    monkeypatch.setattr("agent_toolkit._atk.run_skill_batch._prepare", prepare)
    eligible = ordinary == "inactive" or (manual and ordinary == "failure-unreported")
    if eligible:
        with pytest.raises(LookupError, match="batch"):
            atk.main(["run-skill", "--args", "batch", "agent-toolkit:review-session"])
        manifest = session_review.read(next((session_review.directory() / "runs").glob("*.json")))
        assert {target["session_id"] for target in manifest["targets"]} == {"batch", "ordinary"}
        assert datetime.datetime.fromisoformat(manifest["started_at"]).tzinfo is not None
    else:
        with pytest.raises(SystemExit) as result:
            atk.main(["run-skill", "--args", "batch", "agent-toolkit:review-session"])
        assert result.value.code == 0
        assert not list((session_review.directory() / "runs").glob("*.json"))
    assert any(target["session_id"] == "batch" for target in session_review.pending())


@pytest.mark.parametrize("manual", [False, True])
def test_public_cli_applies_interval_to_targets_arriving_during_batch(tmp_path, monkeypatch, manual):
    _pending("initial")
    if not manual:
        launch_id = "a" * 32
        monkeypatch.setenv(session_review.LAUNCH_ENV, launch_id)
        session_review.write(session_review.directory() / "launches" / f"{launch_id}.json", {"status": "starting"})
    scope = tmp_path / "scope.json"
    session_review.write(scope, {})
    calls = []

    def prepare(target, **kwargs):
        del kwargs
        return {"session_id": target["session_id"], "scope_path": str(scope)}

    def execute(args, **kwargs):
        del kwargs
        path = pathlib.Path(args.batch_manifest)
        manifest = session_review.read(path)
        calls.append([target["session_id"] for target in manifest["targets"]])
        session_review.write(path, {**manifest, "analysis_succeeded": True})
        return 0

    def complete(prepared, **kwargs):
        del kwargs
        (session_review.directory() / "pending" / f"claude-{prepared['session_id']}.json").unlink()
        if prepared["session_id"] == "initial":
            _pending("later")

    monkeypatch.setattr("agent_toolkit._atk.run_skill_batch._prepare", prepare)
    monkeypatch.setattr(run_skill, "_dispatch_once", execute)
    monkeypatch.setattr(session_review, "complete", complete)
    monkeypatch.setattr("agent_toolkit._atk.wi.add.check_run_report_sync", lambda *a, **k: None)
    monkeypatch.setattr(session_activity, "review_activity", lambda *a, **k: types.SimpleNamespace(has_activity=False))
    with pytest.raises(SystemExit) as result:
        atk.main(["run-skill", "--args", "batch", "agent-toolkit:review-session"])
    assert result.value.code == 0
    assert calls == ([["initial"], ["later"]] if manual else [["initial"]])
    assert bool(session_review.pending()) is not manual


def test_public_cli_skips_batch_when_other_target_cannot_be_prepared(tmp_path, monkeypatch):
    _pending("batch", batch=True)
    _pending("ordinary")
    scope = tmp_path / "scope.json"
    session_review.write(scope, {})
    failures = []
    work_dir = managed_temp.create_managed_temp("review-batch")

    def prepare(target, **kwargs):
        del kwargs
        if target["session_id"] == "ordinary":
            raise ValueError("通常対象の記録がない")
        return {"session_id": target["session_id"], "scope_path": str(scope), "work_dir": str(work_dir)}

    def failure(manifest, path, reason, **kwargs):
        del manifest, kwargs
        failures.append(reason)
        writer = session_review.BatchWriter(path)
        writer.fail("failure", reason)
        writer.report_failure(synced=True)

    def unexpected(args, **kwargs):
        del args, kwargs
        raise AssertionError("バッチ記録だけではモデルを起動しない")

    monkeypatch.setattr("agent_toolkit._atk.run_skill_batch._prepare", prepare)
    monkeypatch.setattr("agent_toolkit._atk.run_skill_batch_failures.fail_batch", failure)
    monkeypatch.setattr(run_skill, "_dispatch_once", unexpected)
    monkeypatch.setattr(session_activity, "review_activity", lambda *a, **k: types.SimpleNamespace(has_activity=False))
    with pytest.raises(SystemExit) as result:
        atk.main(["run-skill", "--args", "batch", "agent-toolkit:review-session"])
    assert result.value.code == 1
    assert len(failures) == 1 and "通常対象の記録がない" in failures[0]
    assert {target["session_id"] for target in session_review.pending()} == {"batch", "ordinary"}
    assert not work_dir.exists(), "対象が残らない準備の領域はすぐ回収する"


def _automatic_launch(monkeypatch, launch_id):
    monkeypatch.setenv(session_review.LAUNCH_ENV, launch_id)
    session_review.write(session_review.directory() / "launches" / f"{launch_id}.json", {"status": "starting"})


def _run_cli():
    with pytest.raises(SystemExit) as result:
        atk.main(["run-skill", "--args", "batch", "agent-toolkit:review-session"])
    return result.value.code


@pytest.mark.usefixtures("leaf_git_commands", "hosted_review")
def test_public_cli_concurrent_launches_create_one_run(tmp_path, monkeypatch):
    notes = git_repository.init_repository(tmp_path / "reports")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))

    def record(name, *, batch=False):
        transcript = tmp_path / f"{name}.jsonl"
        transcript.write_text(
            json.dumps({"type": "user", "timestamp": "2026-10-28T00:00:00Z", "message": {"role": "user", "content": "要求"}})
            + "\n",
            encoding="utf-8",
        )
        with monkeypatch.context() as context:
            if batch:
                context.setenv(session_review.BATCH_ENV, "batch")
            else:
                context.delenv(session_review.BATCH_ENV, raising=False)
            session_review.record(
                {
                    "hook_event_name": "SessionStart",
                    "session_id": name,
                    "transcript_path": str(transcript),
                    "cwd": str(tmp_path),
                },
                host="claude",
            )
        return transcript

    record("batch", batch=True)
    transcript = record("ordinary")
    executed = []
    failures = []

    def invoke(request):
        argv, environment = request
        with monkeypatch.context() as context:
            for key in (session_review.LAUNCH_ENV, session_review.BATCH_ENV):
                context.delenv(key, raising=False)
            for key, value in environment.items():
                context.setenv(key, value)
            with pytest.raises(SystemExit) as result:
                atk.main(argv[2:])
            return result.value.code

    def execute(args, **kwargs):
        del kwargs
        path = pathlib.Path(args.batch_manifest)
        executed.append(path)
        manifest = session_review.read(path)
        assert {target["session_id"] for target in manifest["targets"]} == {"batch", "ordinary"}
        assert {prepared["session_id"] for prepared in manifest["prepared"]} == {"batch", "ordinary"}
        assert all(pathlib.Path(prepared["scope_path"]).is_file() for prepared in manifest["prepared"])
        record("later")
        assert invoke(requests[1]) == 1
        with monkeypatch.context() as context:
            context.setenv(session_review.BATCH_ENV, str(path))
            add.add_entries(
                notes,
                messages=["---\nrun_skill_report: true\n---\n# 振り返り結果\n\n確認した。"],
                target_repo="example.com/team/repo",
                source="run-skill",
                now=datetime.datetime.now(datetime.UTC),
                entry_type="uwi",
                scope=session_review.BATCH_SCOPE,
                question_type="post-approval",
            )
            prepare_and_record_batch_analysis(path)
            assert run_script.dispatch(argparse.Namespace(script_name="session-review-state", script_args=["finish"])) == 0
        return 0

    def failure(manifest, path, reason, **kwargs):
        del manifest, path, kwargs
        failures.append(reason)

    monkeypatch.setattr("agent_toolkit._atk.run_skill_batch_failures.fail_batch", failure)
    monkeypatch.setattr(run_skill, "_dispatch_once", execute)
    monkeypatch.setattr(session_activity, "review_activity", lambda *a, **k: types.SimpleNamespace(has_activity=False))
    monkeypatch.setattr("agent_toolkit._atk.wi.repo.resolve_repo_id_or_raise", lambda *a, **k: None)
    with monkeypatch.context() as context:
        requests = _capture_batch_launches(context)
        for event, module in (("SessionStart", "rules_context"), ("SessionEnd", "session_end_cleanup")):
            payload = {
                "hook_event_name": event,
                "source": "startup",
                "session_id": "ordinary",
                "transcript_path": str(transcript),
                "cwd": str(tmp_path),
            }
            context.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode())))
            assert hook.main([module]) == 0
    assert len(requests) == 2
    assert invoke(requests[0]) == 0
    assert len(executed) == 1
    assert len(list((session_review.directory() / "runs").glob("*.json"))) == 1
    assert session_review.read(executed[0])["status"] == "completed"
    second_launch = requests[1][1][session_review.LAUNCH_ENV]
    assert session_review.read(session_review.directory() / "launches" / f"{second_launch}.json")["status"] == "settled"
    assert not failures

    assert [target["session_id"] for target in session_review.pending()] == ["later"]


@pytest.mark.usefixtures("hosted_review")
def test_public_failed_run_defers_automatic_retry_but_accepts_manual(tmp_path, monkeypatch):
    _pending("ordinary")
    scope = tmp_path / "scope.json"
    session_review.write(scope, {})
    failures = []

    def prepare(target, **kwargs):
        del kwargs
        return {"session_id": target["session_id"], "scope_path": str(scope)}

    def failure(manifest, path, reason, **kwargs):
        del manifest, kwargs
        failures.append(reason)
        writer = session_review.BatchWriter(path)
        writer.fail("failure", reason)
        writer.report_failure(synced=True)

    def failed_execution(args, **kwargs):
        del args, kwargs
        return 3

    monkeypatch.setattr("agent_toolkit._atk.run_skill_batch._prepare", prepare)
    monkeypatch.setattr("agent_toolkit._atk.run_skill_batch_failures.fail_batch", failure)
    monkeypatch.setattr(run_skill, "_dispatch_once", failed_execution)
    monkeypatch.setattr(session_activity, "review_activity", lambda *a, **k: types.SimpleNamespace(has_activity=False))
    _automatic_launch(monkeypatch, "a" * 32)
    assert _run_cli() == 3
    assert len(failures) == 1
    monkeypatch.delenv(session_review.LAUNCH_ENV)
    spawned = _capture_batch_launches(monkeypatch)
    payload = {"hook_event_name": "SessionStart", "source": "startup", "session_id": "next", "cwd": str(tmp_path)}
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode())))
    monkeypatch.setattr(
        "agent_toolkit._atk.wi.repo.resolve_repo_id_or_raise", lambda *a, **k: "https://github.com/ak110/dotfiles"
    )
    assert hook.main(["rules_context"]) == 0
    assert not spawned
    assert len(failures) == 1
    reached = []

    def manual_prepare(target, **kwargs):
        del kwargs
        reached.append(target["session_id"])
        raise LookupError("準備まで到達")

    monkeypatch.setattr("agent_toolkit._atk.run_skill_batch._prepare", manual_prepare)
    with pytest.raises(LookupError, match="準備まで到達"):
        atk.main(["run-skill", "--args", "batch", "agent-toolkit:review-session"])
    assert reached
    assert "ordinary" in {target["session_id"] for target in session_review.pending()}
