"""非同期振り返りのhookからrun-skill・状態・報告へ渡る契約を隔離して検証する。"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import subprocess
import sys
import sysconfig
import types

import filelock
import pytest

from agent_toolkit._atk import run_script, run_skill_batch, run_skill_batch_hook, weekly_schedule
from agent_toolkit._atk.wi import add, add_reports, layout, sync, uwi
from agent_toolkit._common import atomic_file, display_time, session_activity, session_review
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.failure_records import failure_entries
from agent_toolkit._testing.run_skill_support import prepare_and_record_batch_analysis
from agent_toolkit._testing.wi_bodies import UWI_DECISION_FIELDS

_REAL_REPORT_CPU = pytest.mark.cpu_limit(
    2.0,
    reason=(
        "モデル呼出しは代用し、実Gitの報告保存・復帰か実生存所有者"
        + "の重複起動拒否だけを実行する。同群Linux CI所有CPU"
        + "最大0.378秒。"
    ),
)


@pytest.fixture(autouse=True)
def _isolate_session_inputs(monkeypatch):
    monkeypatch.setenv(session_review.LAUNCH_ENV, "f" * 32)
    monkeypatch.delenv(session_review.LAUNCH_ENV, raising=False)

    monkeypatch.setattr(session_activity, "host_processes", lambda: ())


def _target(tmp_path, name, target_repo: str | None = "https://example.com/team/repo", *, filename: str | None = None):
    transcript = tmp_path / (filename or f"{name}.jsonl")
    transcript.write_text(
        json.dumps({"type": "user", "timestamp": "2026-10-28T00:00:00Z", "message": {"role": "user", "content": "初期要求"}})
        + "\n",
        encoding="utf-8",
    )
    session_review.record(
        {"hook_event_name": "SessionStart", "session_id": name, "transcript_path": str(transcript), "cwd": str(tmp_path)},
        host="claude",
        target_repo=target_repo,
    )


def _args(mode="auto"):
    if mode == "auto":
        os.environ.setdefault(session_review.LAUNCH_ENV, "a" * 32)
        path = session_review.directory() / "launches" / f"{os.environ[session_review.LAUNCH_ENV]}.json"
        if not path.exists():
            session_review.write(path, {"status": "starting", "host": "codex", "event": "SessionStart"})
    else:
        os.environ.pop(session_review.LAUNCH_ENV, None)
    return argparse.Namespace(skill="agent-toolkit:review-session", args="batch", timeout=60, target_repo=None, work_dir=None)


def _notes():
    path = pathlib.Path(os.environ["AGENT_TOOLKIT_PRIVATE_NOTES"])
    git_repository.init_repository(path)
    return path


@pytest.mark.parametrize("legacy", [False, True])
@_REAL_REPORT_CPU
def test_recovers_finished_analysis_with_saved_report_scope(tmp_path, monkeypatch, legacy):
    notes = _notes()
    origin = git_repository.init_bare_repository(tmp_path / "origin.git")
    git_repository.run_git(notes, "remote", "add", "origin", str(origin))
    git_repository.run_git(notes, "commit", "--allow-empty", "-m", "base")
    git_repository.run_git(notes, "push", "-u", "origin", "HEAD")
    _target(tmp_path, "old-session")
    target = session_review.pending()[0]
    prepared = run_skill_batch._prepare(target)  # noqa: SLF001  # pylint: disable=protected-access
    assert prepared is not None
    run_id = "b" * 32
    scope = session_review.LEGACY_BATCH_SCOPE if legacy else session_review.BATCH_SCOPE
    monkeypatch.setenv("AGENT_TOOLKIT_RUN_SKILL_ID", run_id)
    names = add.add_entries(
        notes,
        messages=[
            f"---\nrun_skill_report: true\n---\n# 結果\n\n準備済み範囲を分析した。\n\n## 判断材料\n\n{UWI_DECISION_FIELDS}"
        ],
        target_repo=target["target_repo"],
        source="run-skill",
        now=datetime.datetime.now(datetime.UTC),
        entry_type="uwi",
        scope=scope,
        question_type="post-approval",
    )
    assert uwi.answer_uwi(notes, filename=names[0], answer=uwi.POST_APPROVAL_CHOICES[0], storage=sync.Storage(local_only=True))
    path = session_review.directory() / "runs" / f"{run_id}.json"
    value = {
        "run_id": run_id,
        "manifest_path": str(path),
        "status": "failed",
        "targets": [target],
        "prepared": [prepared],
        "analysis_succeeded": True,
        "failure_key": "interrupted",
        "error": "中断",
    }
    if not legacy:
        value["report_scope"] = scope
    session_review.write(path, value)

    def unexpected(args):
        raise AssertionError("保存済みの分析を回復し、モデルは再起動しない")

    assert run_skill_batch.dispatch(_args("manual"), unexpected) == 0
    assert not session_review.pending()
    assert session_review.read(path)["status"] == "completed"


@pytest.mark.parametrize(
    ("host", "command"), [("claude", "/atk-mode review-session batch"), ("codex", "$atk-mode review-session batch")]
)
def test_hook_disabled_announces_start_form_of_each_host(tmp_path, monkeypatch, host, command) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_SESSION_REVIEW_AUTO_START", "false")
    transcript = tmp_path / "main.jsonl"
    transcript.write_text("{}\n", encoding="utf-8")
    notice = run_skill_batch_hook.hook_request(
        {"hook_event_name": "SessionStart", "session_id": "main", "cwd": str(tmp_path), "transcript_path": str(transcript)},
        host=host,
    )
    assert notice is not None
    assert f"`{command}`を実行してください。" in notice


def test_hook_disabled_records_and_announces_pending(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_SESSION_REVIEW_AUTO_START", "false")
    notice = run_skill_batch_hook.hook_request(
        {"hook_event_name": "SessionStart", "session_id": "main", "cwd": str(tmp_path)}, host="codex"
    )
    assert notice is not None
    assert "1件" in notice and "`$atk-mode review-session batch`" in notice
    assert session_review.pending()[0]["host"] == "codex"
    assert run_skill_batch_hook.hook_request({"hook_event_name": "SessionEnd", "session_id": "main"}, host="codex") is None


def _request_batch_start(tmp_path, monkeypatch, spawn) -> None:
    monkeypatch.setattr(weekly_schedule, "latest_scheduled_slot", lambda _now: None)
    monkeypatch.setattr(run_skill_batch.repo, "resolve_repo_id_or_raise", lambda *args, **kwargs: "example.com/team/repo")
    monkeypatch.setattr(session_activity, "host_process", object)
    monkeypatch.setattr(run_skill_batch.subprocess, "Popen", spawn)
    run_skill_batch_hook.hook_request(
        {
            "hook_event_name": "SessionStart",
            "session_id": "main",
            "cwd": str(tmp_path),
            "transcript_path": str(tmp_path / "main.jsonl"),
        },
        host="claude",
    )


@pytest.mark.parametrize(("platform", "denied"), [("linux", False), ("win32", False), ("win32", True)])
def test_hook_launches_existing_cli_detached_without_console_window(tmp_path, monkeypatch, platform, denied) -> None:
    """Windowsでは非表示で離脱し、離脱できなければJobを継承せずに失敗する。"""
    calls = []
    argvs = []

    def spawn(argv, **kwargs):
        argvs.append(argv)
        calls.append(kwargs)
        if denied:
            raise PermissionError(5, "アクセスが拒否されました。")
        return types.SimpleNamespace(pid=None, wait=lambda: 0)

    monkeypatch.setattr(run_skill_batch_hook, "sys", types.SimpleNamespace(**(vars(sys) | {"platform": platform})))
    _request_batch_start(tmp_path, monkeypatch, spawn)
    assert len(calls) == 1
    assert argvs[0][-4:] == ["run-skill", "--args", "batch", "agent-toolkit:review-session"]
    assert calls[0]["stdin"] == run_skill_batch.subprocess.DEVNULL
    if platform == "win32":
        # Win32のDETACHED_PROCESS=0x8、CREATE_NO_WINDOW=0x08000000、CREATE_NEW_PROCESS_GROUP=0x200。
        assert calls[0]["creationflags"] & 0x00000008 == 0
        assert calls[0]["creationflags"] & 0x08000000
        assert calls[0]["creationflags"] & 0x00000200
        # hookを所有するJobの終了と一緒に回収されないよう、CREATE_BREAKAWAY_FROM_JOB=0x01000000で離脱する。
        assert calls[0]["creationflags"] & 0x01000000
        assert calls[0]["start_new_session"] is False
    else:
        assert calls[0]["start_new_session"] is True

    if denied:
        logs = list((session_review.directory() / "launches").glob("*.log"))
        assert len(logs) == 1
        assert "独立起動に失敗" in logs[0].read_text(encoding="utf-8")


@pytest.mark.parametrize("event", ["SessionStart", "SessionEnd"])
@pytest.mark.parametrize("host", ["claude", "codex"])
def test_hook_cli_resolves_package_without_editable_install(tmp_path, monkeypatch, event, host) -> None:
    # -Sでeditableの.pthだけを読ませず、依存パッケージは同じ環境から利用する。
    monkeypatch.setenv("PYTHONPATH", sysconfig.get_path("purelib"))
    _target(tmp_path, "main")
    monkeypatch.setattr(run_skill_batch.repo, "resolve_repo_id_or_raise", lambda *args, **kwargs: "example.com/team/repo")
    monkeypatch.setattr(session_activity, "host_process", object)
    original_popen = subprocess.Popen
    results = []

    def spawn(argv, **kwargs):
        with original_popen(
            [argv[0], "-S", *argv[1:], "--help"],
            cwd=kwargs["cwd"],
            env=kwargs["env"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as child:
            stdout, stderr = child.communicate(timeout=30)
            results.append((child.returncode, stdout, stderr))
        return types.SimpleNamespace(pid=None, wait=lambda: 0)

    monkeypatch.setattr(run_skill_batch.subprocess, "Popen", spawn)
    run_skill_batch_hook.hook_request({"hook_event_name": event, "session_id": "main", "cwd": str(tmp_path)}, host=host)
    assert len(results) == 1
    code, stdout, stderr = results[0]
    assert code == 0, stderr.decode("utf-8", errors="replace")
    assert "atk run-skill" in stdout.decode("utf-8")


@pytest.mark.parametrize("condition", ["empty", "active", "locked", "running"])
def test_hook_launch_normal_outcomes_do_not_report_failure(tmp_path, monkeypatch, condition):
    """対象なし・活動中のみ・排他・実行中を受付前失敗から区別する。"""
    launch_id = "a" * 32
    path = session_review.directory() / "launches" / f"{launch_id}.json"
    session_review.write(
        path, {"status": "starting", "exited": True, "host": "codex", "event": "SessionEnd", "log_path": "log"}
    )
    monkeypatch.setenv(session_review.LAUNCH_ENV, launch_id)

    def unexpected(args):
        raise AssertionError("モデルは起動しない")

    if condition == "active":
        _target(tmp_path, "active")
        monkeypatch.setattr(
            session_activity, "review_activity", lambda *args, **kwargs: types.SimpleNamespace(has_activity=True)
        )
    if condition == "running":
        identity = run_skill_batch.session_registry.ProcessIdentity.of(os.getpid())
        assert identity is not None
        value = session_review.read(path)
        value["process"] = identity.payload()
        session_review.write(path, value)
    elif condition == "locked":
        with filelock.FileLock(str(session_review.directory() / "batch.lock")):
            assert run_skill_batch.dispatch(_args(), unexpected) == 1
    else:
        assert run_skill_batch.dispatch(_args(), unexpected) == 0
    assert session_review.launch_notice("claude") is None
    assert bool(session_review.pending()) == (condition == "active")


def test_early_launch_exit_records_code_and_notifies_once(monkeypatch):
    launch_id = "b" * 32
    monkeypatch.setenv(session_review.LAUNCH_ENV, launch_id)
    path = session_review.directory() / "launches" / f"{launch_id}.json"
    session_review.write(path, {"status": "starting", "host": "claude", "event": "SessionStart", "log_path": "empty.log"})

    session_review.launch_exited(17)

    assert session_review.read(path)["exit_code"] == 17
    notice = session_review.launch_notice("claude")
    assert notice is not None and "終了コード17" in notice
    assert session_review.launch_notice("claude") is None


@_REAL_REPORT_CPU
@pytest.mark.parametrize("followup", [False, True])
@pytest.mark.parametrize("ledger_write_failures", [0, 1, 3])
def test_batch_prepares_all_and_commits_scope_after_one_report(tmp_path, monkeypatch, followup, ledger_write_failures) -> None:
    notes = _notes()
    plugin = tmp_path / "cached-plugin"
    plugin.mkdir()
    monkeypatch.setattr(run_skill_batch, "PLUGIN_ROOT", plugin)
    _target(tmp_path, "one")
    _target(tmp_path, "two")
    for name in ("one", "two"):
        with (tmp_path / f"{name}.jsonl").open("a", encoding="utf-8") as stream:
            for entry in failure_entries("tool-failure", "診断", "failed"):
                stream.write(json.dumps(entry, ensure_ascii=False) + "\n")

    ledger_path = session_review.directory() / "failure-signatures.jsonl"
    atomic_write = atomic_file.atomic_write
    ledger_writes = []
    ledger_unwritable = ledger_write_failures == 3

    def write(path, *args, **kwargs):
        if path == ledger_path:
            ledger_writes.append(path)
            if len(ledger_writes) <= ledger_write_failures:
                raise OSError("isolated ledger write failure")
        return atomic_write(path, *args, **kwargs)

    monkeypatch.setattr(atomic_file, "atomic_write", write)
    calls = []

    def execute(args):
        result = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"], cwd=args.work_dir, capture_output=True, check=False
        )
        assert result.stdout.strip() == b"true", "Not inside a trusted directory and --skip-git-repo-check was not specified."
        assert pathlib.Path(args.work_dir) == notes.resolve()
        assert args.target_repo == "https://example.com/team/repo"

        manifest = session_review.read(pathlib.Path(args.batch_manifest))
        calls.append(manifest)
        assert len(manifest["prepared"]) == 2
        assert len(session_review.pending()) == 2
        assert not any(item.get("failure_key") or item.get("failure_unreported") for item in session_review.pending())
        first, second = manifest["prepared"]
        assert first["failure_ledger_skipped"] == second["failure_ledger_skipped"] == int(ledger_unwritable)
        assert first["candidate_counts"] == {}
        assert second["candidate_counts"] == ({} if ledger_unwritable else {"tool-failure": 1})
        if ledger_unwritable:
            for item in (first, second):
                records = pathlib.Path(item["work_dir"]) / "bundle" / "review-index.jsonl"
                rows = [json.loads(line) for line in records.read_text(encoding="utf-8").splitlines()]
                [failure] = [row for row in rows if row["candidate_kind"] == "tool-failure"]
                assert failure["state"] == "single-failure"
                assert not failure.get("failure_session_count")
        if followup:
            transcript = tmp_path / "one.jsonl"
            with transcript.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"type": "user", "message": {"role": "user", "content": "追記"}}) + "\n")
            session_review.record(
                {"hook_event_name": "SessionStart", "session_id": "one", "transcript_path": str(transcript)},
                host="claude",
                target_repo="https://example.com/team/repo",
            )
        monkeypatch.setenv("AGENT_TOOLKIT_RUN_SKILL_ID", args.run_id)
        monkeypatch.setenv(session_review.BATCH_ENV, args.batch_manifest)
        add.add_entries(
            notes,
            messages=[
                f"---\nrun_skill_report: true\n---\n# 振り返り結果\n\n2件を確認した。\n\n## 判断材料\n\n{UWI_DECISION_FIELDS}"
            ],
            target_repo=args.target_repo,
            source="run-skill",
            now=datetime.datetime.now(datetime.UTC),
            entry_type="uwi",
            scope=session_review.BATCH_SCOPE,
            question_type="post-approval",
        )
        prepare_and_record_batch_analysis(args.batch_manifest)
        assert run_script.dispatch(argparse.Namespace(script_name="session-review-state", script_args=["finish"])) == 0
        return 0

    assert run_skill_batch.dispatch(_args(), execute) == 0
    assert len(ledger_writes) == (3 if ledger_write_failures else 1)
    assert ledger_path.is_file() != ledger_unwritable
    assert len(calls) == 1
    if followup:
        [pending] = session_review.pending()
        assert pending["session_id"] == "one"
        assert pending["generation"] != calls[0]["prepared"][0]["generation"]
    else:
        assert not session_review.pending()
    reviewed = session_review.directory() / "reviewed"
    assert session_review.read(reviewed / "claude-one.json")["session_id"] == "one"
    assert not (reviewed / "claude-different.json").exists()
    assert len(list(layout.iter_entry_paths(notes))) == 1


def test_usage_limited_batch_is_preserved_until_due(tmp_path, monkeypatch, capsys) -> None:
    _target(tmp_path, "awaiting-reset")
    args = _args("manual")

    def pause(run_args):
        run_args.batch_usage_resume_at = 200.0
        return 86

    assert run_skill_batch.dispatch(args, pause) == 86
    [path] = list((session_review.directory() / "runs").glob("*.json"))
    state = session_review.read(path)
    assert state["status"] == "usage-limit-paused"
    assert state["usage_resume_at"] == 200.0
    assert state["targets"][0]["session_id"] == "awaiting-reset"
    assert session_review.pending()[0]["session_id"] == "awaiting-reset"
    assert not state.get("failure_key")

    def unexpected(_args):
        pytest.fail("解除予定時刻前に新しいbatchを起動した")

    monkeypatch.setattr(run_skill_batch, "time", types.SimpleNamespace(time=lambda: 199.0))
    assert run_skill_batch.dispatch(_args("manual"), unexpected) == 0
    assert f"利用上限の解除待ち: {display_time.format_display_time(200.0)}。" in capsys.readouterr().err
    assert session_review.read(path) == state

    record = types.SimpleNamespace(
        input=types.SimpleNamespace(
            skill="agent-toolkit:review-session", arguments="batch", target_repo=None, run_id=state["run_id"]
        ),
        status="interrupted",
        executor=None,
        remaining=30,
        work_dir=tmp_path,
    )
    monkeypatch.setattr(run_skill_batch.run_skill_state, "load", lambda _run_id: record)
    monkeypatch.setattr(run_skill_batch, "time", types.SimpleNamespace(time=lambda: 201.0))

    def pause_again(run_args):
        assert run_args.batch_manifest == str(path) and run_args.run_id == state["run_id"]
        run_args.batch_usage_resume_at = 300.0
        return 86

    assert run_skill_batch.dispatch(_args("auto"), pause_again) == 86
    assert list(path.parent.glob("*.json")) == [path]
    assert session_review.read(path)["usage_resume_at"] == 300.0
    assert not session_review.read(path).get("failure_key")

    def succeed(run_args):
        assert run_args.batch_manifest == str(path) and run_args.run_id == state["run_id"]
        session_review.BatchWriter(path).analyze()
        return 0

    monkeypatch.setattr(run_skill_batch, "time", types.SimpleNamespace(time=lambda: 301.0))
    monkeypatch.setattr(
        add,
        "check_run_report_sync",
        lambda *_args, **kw: None if kw["run_id"] == state["run_id"] else add_reports.RunReportGap("報告用UWIが無い", {}),
    )
    assert run_skill_batch.dispatch(_args("auto"), succeed) == 0
    assert list(path.parent.glob("*.json")) == [path]
    assert session_review.read(path)["status"] == "completed"
    assert not session_review.pending()


@_REAL_REPORT_CPU
def test_failure_blocks_auto_but_manual_can_retry_without_duplicate_report(tmp_path, monkeypatch) -> None:
    notes = _notes()
    _target(tmp_path, "one")
    calls = []

    def fail(args):
        calls.append(args)
        return 124

    assert run_skill_batch.dispatch(_args(), fail) == 124
    assert run_skill_batch.dispatch(_args(), fail) == 0
    assert len(calls) == 1
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_SESSION_REVIEW_AUTO_START", "false")
    assert run_skill_batch.dispatch(_args(), fail) == 0
    assert len(calls) == 1 and session_review.pending()
    assert run_skill_batch.dispatch(_args("manual"), fail) == 124
    assert len(calls) == 2 and len(list(layout.iter_entry_paths(notes))) == 1
    assert session_review.pending()
    body = _failure_awis(notes)[0].read_text(encoding="utf-8")
    assert "adopted・rejectedで終了" in body and "バージョンが変わった場合に再試行" in body
    assert "atk run-skill agent-toolkit:review-session --args batch" in body
    assert "`session_review_auto_start=true`で開始条件を満たす場合に限り" in body
    assert "`session_review_auto_start=false`の場合は自動起動しないため、手動実行する" in body
    assert "振り返りが自動で再試行される" not in body


def test_global_lock_prevents_different_repo_execution(tmp_path) -> None:
    _target(tmp_path, "one")

    def unexpected(args):
        raise AssertionError("モデルは起動しない")

    with filelock.FileLock(str(session_review.directory() / "batch.lock")):
        assert run_skill_batch.dispatch(_args(), unexpected) == 1


@_REAL_REPORT_CPU
def test_missing_finish_keeps_report_and_suppresses_auto_retry(tmp_path, monkeypatch) -> None:
    notes = _notes()
    _target(tmp_path, "one")
    calls = []

    def execute(args):
        calls.append(args)
        monkeypatch.setenv("AGENT_TOOLKIT_RUN_SKILL_ID", args.run_id)
        add.add_entries(
            notes,
            messages=[
                "---\nrun_skill_report: true\n---\n# 振り返り結果\n\n報告まで保存した。\n\n"
                f"## 判断材料\n\n{UWI_DECISION_FIELDS}"
            ],
            target_repo=args.target_repo,
            source="run-skill",
            now=datetime.datetime.now(datetime.UTC),
            entry_type="uwi",
            scope=session_review.BATCH_SCOPE,
            question_type="post-approval",
        )
        return 0

    assert run_skill_batch.dispatch(_args(), execute) == 1
    assert run_skill_batch.dispatch(_args(), execute) == 0
    assert len(calls) == 1
    assert len(list(layout.iter_entry_paths(notes))) == 2
    failures = _failure_awis(notes)
    assert len(failures) == 1
    assert "analysis-incomplete" in failures[0].read_text(encoding="utf-8")


def test_active_target_is_not_prepared(tmp_path, monkeypatch) -> None:
    _target(tmp_path, "one")

    def active(session_ids, **kwargs):
        del kwargs
        return session_activity.ActivitySnapshot(frozenset(session_ids), ("活動中",))

    monkeypatch.setattr(session_activity, "review_activity", active)

    def unexpected(args):
        raise AssertionError("モデルは起動しない")

    assert run_skill_batch.dispatch(_args(), unexpected) == 0
    assert len(session_review.pending()) == 1


@pytest.mark.parametrize("other", [None, "ready", "broken"])
@_REAL_REPORT_CPU
def test_activity_resumed_after_selection_is_deferred(tmp_path, monkeypatch, other) -> None:
    """選定後の活動再開はpendingへ残し、真の準備失敗だけを抑止する。"""
    notes = _notes()
    _target(tmp_path, "resumed")
    if other is not None:
        _target(tmp_path, other)
    if other == "broken":
        (tmp_path / "broken.jsonl").unlink()
        (tmp_path / "broken.jsonl").mkdir()
    queries = 0

    def activity(session_ids, **kwargs):
        nonlocal queries
        del kwargs
        if session_ids == {"resumed"}:
            queries += 1
        active = session_ids == {"resumed"} and queries > 1
        return session_activity.ActivitySnapshot(frozenset(session_ids) if active else frozenset(), ())

    monkeypatch.setattr(session_activity, "review_activity", activity)
    calls = []

    def execute(args):
        manifest = session_review.read(pathlib.Path(args.batch_manifest))
        calls.append([target["session_id"] for target in manifest["targets"]])
        monkeypatch.setenv("AGENT_TOOLKIT_RUN_SKILL_ID", args.run_id)
        monkeypatch.setenv(session_review.BATCH_ENV, args.batch_manifest)
        add.add_entries(
            notes,
            messages=[
                f"---\nrun_skill_report: true\n---\n# 振り返り結果\n\n対象を確認した。\n\n## 判断材料\n\n{UWI_DECISION_FIELDS}"
            ],
            target_repo=args.target_repo,
            source="run-skill",
            now=datetime.datetime.now(datetime.UTC),
            entry_type="uwi",
            scope=session_review.BATCH_SCOPE,
            question_type="post-approval",
        )
        prepare_and_record_batch_analysis(args.batch_manifest)
        assert run_script.dispatch(argparse.Namespace(script_name="session-review-state", script_args=["finish"])) == 0
        return 0

    assert run_skill_batch.dispatch(_args("manual"), execute) == (1 if other == "broken" else 0)
    assert calls == ([["ready"]] if other == "ready" else [])
    deferred = next(target for target in session_review.pending() if target["session_id"] == "resumed")
    assert not deferred.get("failure_key") and not deferred.get("failure_unreported")
    failures = _failure_awis(notes)
    assert len(failures) == (1 if other == "broken" else 0)
    if failures:
        assert '"session_id": "broken"' in failures[0].read_text(encoding="utf-8")
    # 元対象の準備は、活動が終わった後の次の公開batchから再試行できる。
    if other is None:
        monkeypatch.setattr(
            session_activity, "review_activity", lambda *args, **kwargs: session_activity.ActivitySnapshot(frozenset(), ())
        )
        assert run_skill_batch.dispatch(_args("manual"), execute) == 0
        assert calls == [["resumed"]] and not session_review.pending()


def _failure_awis(notes: pathlib.Path) -> list[pathlib.Path]:
    """失敗報告として保存されたAWIを返す。"""
    return [
        path
        for path in layout.iter_entry_paths(notes)
        if "session_review_failure_key:" in path.read_text(encoding="utf-8") and "type: awi" in path.read_text(encoding="utf-8")
    ]


def _fail_prepare_for(monkeypatch, names: set[str]) -> list[str]:
    """指定した対象の準備だけを、実記録で観測した未確認範囲の失敗と同じ形で失敗させる。"""
    original = run_skill_batch._prepare  # pylint: disable=protected-access
    calls: list[str] = []

    def prepare(target):
        calls.append(target["session_id"])
        if target["session_id"] in names:
            raise ValueError(f"prepareに未確認範囲がある: {target['session_id']}")
        return original(target)

    monkeypatch.setattr(run_skill_batch, "_prepare", prepare)
    return calls


def _report_and_finish(notes, monkeypatch, calls):

    def execute(args):
        calls.append(session_review.read(pathlib.Path(args.batch_manifest)))
        monkeypatch.setenv("AGENT_TOOLKIT_RUN_SKILL_ID", args.run_id)
        monkeypatch.setenv(session_review.BATCH_ENV, args.batch_manifest)
        add.add_entries(
            notes,
            messages=[
                f"---\nrun_skill_report: true\n---\n# 振り返り結果\n\n確認した。\n\n## 判断材料\n\n{UWI_DECISION_FIELDS}"
            ],
            target_repo=args.target_repo,
            source="run-skill",
            now=datetime.datetime.now(datetime.UTC),
            entry_type="uwi",
            scope=session_review.BATCH_SCOPE,
            question_type="post-approval",
        )
        prepare_and_record_batch_analysis(args.batch_manifest)
        assert run_script.dispatch(argparse.Namespace(script_name="session-review-state", script_args=["finish"])) == 0
        return 0

    return execute
