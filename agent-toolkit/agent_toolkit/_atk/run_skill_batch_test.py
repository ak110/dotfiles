"""非同期振り返りのhookからrun-skill・状態・報告へ渡る契約を隔離して検証する。"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import socket
import subprocess
import sys
import sysconfig
import types

import filelock
import pytest

from agent_toolkit._atk import config, run_script, run_skill_batch, weekly_schedule
from agent_toolkit._atk.wi import add, add_reports, frontmatter, layout, sync, uwi
from agent_toolkit._common import display_time, session_activity, session_review, skill_modes
from agent_toolkit._testing import git_repository, late_descendant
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
    notice = run_skill_batch.hook_request(
        {"hook_event_name": "SessionStart", "session_id": "main", "cwd": str(tmp_path), "transcript_path": str(transcript)},
        host=host,
    )
    assert notice is not None
    assert f"`{command}`を実行してください。" in notice


def test_hook_disabled_records_and_announces_pending(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_SESSION_REVIEW_AUTO_START", "false")
    notice = run_skill_batch.hook_request(
        {"hook_event_name": "SessionStart", "session_id": "main", "cwd": str(tmp_path)}, host="codex"
    )
    assert notice is not None
    assert "1件" in notice and "`$atk-mode review-session batch`" in notice
    assert session_review.pending()[0]["host"] == "codex"
    assert run_skill_batch.hook_request({"hook_event_name": "SessionEnd", "session_id": "main"}, host="codex") is None


def test_hook_does_not_record_or_start_review_for_a_loop_judgment(tmp_path, monkeypatch) -> None:
    """常駐スケジューラーの判断は結果ファイルが報告で、振り返りの対象にも起動の契機にもしない。  pyfltr: allow-comment"""
    calls = []
    monkeypatch.setenv(skill_modes.PROCESS_LOOP_JUDGMENT_ENV, "accept-lane-01-3-1")
    _request_batch_start(tmp_path, monkeypatch, lambda argv, **kwargs: calls.append(argv))
    assert run_skill_batch.hook_request({"hook_event_name": "SessionEnd", "session_id": "main"}, host="claude") is None
    assert calls == []
    assert session_review.pending() == []


def _request_batch_start(tmp_path, monkeypatch, spawn) -> None:
    monkeypatch.setattr(weekly_schedule, "latest_scheduled_slot", lambda _now: None)
    monkeypatch.setattr(run_skill_batch.repo, "resolve_repo_id_or_raise", lambda *args, **kwargs: "example.com/team/repo")
    monkeypatch.setattr(session_activity, "host_process", object)
    monkeypatch.setattr(run_skill_batch.subprocess, "Popen", spawn)
    run_skill_batch.hook_request(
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

    monkeypatch.setattr(run_skill_batch, "sys", types.SimpleNamespace(**(vars(sys) | {"platform": platform})))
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
    run_skill_batch.hook_request({"hook_event_name": event, "session_id": "main", "cwd": str(tmp_path)}, host=host)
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
def test_batch_prepares_all_and_commits_scope_after_one_report(tmp_path, monkeypatch, followup) -> None:
    notes = _notes()
    _target(tmp_path, "one")
    _target(tmp_path, "two")
    calls = []

    def execute(args):
        manifest = session_review.read(pathlib.Path(args.batch_manifest))
        calls.append(manifest)
        assert len(manifest["prepared"]) == 2
        assert len(session_review.pending()) == 2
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


def test_config_boolean_contract() -> None:
    assert config.resolve_mutable_setting("session_review_auto_start") == "true"
    config.save_mutable_settings({"session_review_auto_start": "false"})
    assert config.resolve_mutable_setting("session_review_auto_start") == "false"
    with pytest.raises(ValueError, match="true, false"):
        config.save_mutable_settings({"session_review_auto_start": "yes"})


@_REAL_REPORT_CPU
def test_failure_awi_close_releases_failed_target(tmp_path, monkeypatch) -> None:
    notes = _notes()
    _target(tmp_path, "one")
    calls = []

    def fail(args):
        calls.append(args)
        return 124

    assert run_skill_batch.dispatch(_args(), fail) == 124
    assert run_skill_batch.dispatch(_args(), fail) == 0
    assert len(calls) == 1
    report = next(layout.iter_entry_paths(notes))
    text = report.read_text(encoding="utf-8")
    report.write_text(text.replace("state: inbox\n", "state: adopted\n", 1), encoding="utf-8")
    monkeypatch.setattr(run_skill_batch.time, "time", lambda: datetime.datetime.now(datetime.UTC).timestamp() + 21600)
    assert run_skill_batch.dispatch(_args(), fail) == 124
    assert len(calls) == 2
    assert len(list(layout.iter_entry_paths(notes))) == 2


@_REAL_REPORT_CPU
def test_batch_uses_most_common_repo_and_unknown_repo_fallback(tmp_path) -> None:
    notes = _notes()
    for name in ("one", "two"):
        _target(tmp_path, name, "https://example.com/team/most")
    _target(tmp_path, "three", "https://example.com/team/other")
    observed = []

    def fail(args):
        observed.append(args.target_repo)
        return 124

    assert run_skill_batch.dispatch(_args(), fail) == 124
    assert observed == ["https://example.com/team/most"]
    for path in (session_review.directory() / "pending").glob("*.json"):
        path.unlink()
    _target(tmp_path, "unknown", None)
    assert run_skill_batch.dispatch(_args("manual"), fail) == 124
    assert observed[-1] == json.loads((run_skill_batch.PLUGIN_ROOT / ".claude-plugin/plugin.json").read_text())["repository"]
    assert len(list(layout.iter_entry_paths(notes))) == 2


@_REAL_REPORT_CPU
def test_orphan_executor_prevents_new_model_before_pid_publish(tmp_path: pathlib.Path) -> None:
    path = session_review.directory() / "runs" / "orphan.json"
    manifest = {"run_id": "orphan", "manifest_path": str(path), "status": "running", "targets": [], "prepared": []}
    session_review.write(path, manifest)
    old_prompt = f'<atk-auto source="run-skill" kind="goal">\n目的\n</atk-auto>\nbatch manifest: {path}'
    with late_descendant.held_process(tmp_path, old_prompt) as child:
        try:

            def unexpected(args):
                raise AssertionError("生存中の子と重複して起動しない")

            assert run_skill_batch.dispatch(_args(), unexpected) == 1
        finally:
            child.terminate()
            child.wait(timeout=10)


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


@_REAL_REPORT_CPU
def test_prepare_failure_isolates_target_and_runs_model_for_rest(tmp_path, monkeypatch) -> None:
    """1対象の準備失敗でも残りの対象でモデルを起動し、失敗対象だけを配布元への是正AWIとともに待ちへ残す。"""
    notes = _notes()
    _target(tmp_path, "one")
    _target(tmp_path, "bad")
    _fail_prepare_for(monkeypatch, {"bad"})
    calls = []

    def execute(args):
        manifest = session_review.read(pathlib.Path(args.batch_manifest))
        calls.append([target["session_id"] for target in manifest["targets"]])
        monkeypatch.setenv("AGENT_TOOLKIT_RUN_SKILL_ID", args.run_id)
        monkeypatch.setenv(session_review.BATCH_ENV, args.batch_manifest)
        add.add_entries(
            notes,
            messages=[
                f"---\nrun_skill_report: true\n---\n# 振り返り結果\n\n1件を確認した。\n\n## 判断材料\n\n{UWI_DECISION_FIELDS}"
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

    assert run_skill_batch.dispatch(_args(), execute) == 1
    assert calls == [["one"]]
    assert [target["session_id"] for target in session_review.pending()] == ["bad"]
    failures = _failure_awis(notes)
    assert len(failures) == 1
    data, body = frontmatter.parse_frontmatter(failures[0].read_text(encoding="utf-8")) or ({}, "")

    assert data["type"] == "awi" and data["source"] == "session-review"
    assert data["target_repo"] == run_skill_batch.repo.resolve_repo_id(
        json.loads((run_skill_batch.PLUGIN_ROOT / ".claude-plugin/plugin.json").read_text())["repository"]
    )
    assert '"session_id": "bad"' in body and "## 完成条件" in body
    assert '"session_id": "one"' not in body


@_REAL_REPORT_CPU
def test_manual_prepare_failure_does_not_retry_same_target(tmp_path, monkeypatch) -> None:
    """失敗中の対象も選ぶ手動実行で、同じ呼び出しの中では準備の失敗を繰り返さない。"""
    _notes()
    _target(tmp_path, "bad")
    calls = _fail_prepare_for(monkeypatch, {"bad"})

    def unexpected(args):
        raise AssertionError("準備できた対象が無いためモデルは起動しない")

    assert run_skill_batch.dispatch(_args("manual"), unexpected) == 1
    assert calls == ["bad"]
    assert session_review.pending()


@_REAL_REPORT_CPU
def test_prepare_failure_diagnostic_reaches_run_record_and_awi(tmp_path) -> None:
    """prepareがstderrへ出す不足項目と詳細を、失敗理由としてrun記録と配布元への是正AWIへ残す。"""
    notes = _notes()
    _target(tmp_path, "gone")
    (tmp_path / "gone.jsonl").unlink()
    (tmp_path / "gone.jsonl").mkdir()

    def unexpected(args):
        raise AssertionError("準備できた対象が無いためモデルは起動しない")

    assert run_skill_batch.dispatch(_args(), unexpected) == 1
    records = [session_review.read(path) for path in (session_review.directory() / "runs").glob("*.json")]
    errors = [record["error"] for record in records if record.get("error")]
    assert len(errors) == 1 and "不足:" in errors[0]
    failures = _failure_awis(notes)
    assert len(failures) == 1
    failure = failures[0].read_text(encoding="utf-8")
    assert "不足:" in failure
    assert all(not record.get("log_path") for record in records)
    assert '"stage": "prepare-or-state"' in failure and '"record_state":' in failure
    assert "実行ログの終了状態" not in failure


def test_prepare_success_keeps_json_and_forwards_stderr(tmp_path, monkeypatch, capsys) -> None:
    _target(tmp_path, "one")

    def dispatch(args, **kwargs):
        del args, kwargs
        print("警告: 補足", file=sys.stderr)
        print(json.dumps({"scope_path": "x"}))
        return 0

    monkeypatch.setattr(run_skill_batch.run_script, "dispatch", dispatch)
    target = session_review.pending()[0]
    prepared = run_skill_batch._prepare(target)  # pylint: disable=protected-access
    assert prepared is not None
    assert prepared["scope_path"] == "x" and prepared["generation"] == target["generation"]
    assert "警告: 補足" in capsys.readouterr().err


@pytest.mark.parametrize("detail", ["記録が存在しない", "作業領域を準備できない", "bundleが不正", "表示予算を超えた"])
@_REAL_REPORT_CPU
def test_prepare_exit_two_preserves_both_diagnostic_streams(tmp_path, monkeypatch, detail) -> None:
    """準備の失敗原因と次操作を、batchの失敗記録と是正AWIまで保持する。"""
    notes = _notes()
    _target(tmp_path, "one")

    def dispatch(args, **kwargs):
        del args, kwargs
        print(f"不足: {detail}。次の操作: 対象入力を確認する", file=sys.stderr)
        print("対象入力の補足")
        return 2

    def unexpected(args, **kwargs):
        del args, kwargs
        raise AssertionError("準備失敗時にモデルを起動しない")

    monkeypatch.setattr(run_skill_batch.run_script, "dispatch", dispatch)
    assert run_skill_batch.dispatch(_args(), unexpected) == 1
    records = [session_review.read(path) for path in (session_review.directory() / "runs").glob("*.json")]
    errors = [record["error"] for record in records if record.get("error")]
    assert len(errors) == 1
    body = _failure_awis(notes)[0].read_text(encoding="utf-8")
    for expected in ("prepareが終了2:", detail, "次の操作: 対象入力を確認する", "対象入力の補足"):
        assert expected in errors[0] and expected in body
    assert session_review.pending()


@pytest.mark.parametrize("reason", ["prepare-or-state: prepareが終了2: 不足", "run-skill-exit-1: 子の回収失敗"])
def test_failure_awi_requires_success_through_failed_phase(reason) -> None:
    """準備成功だけで準備以降の失敗を完了扱いしない完成条件を保存する。"""
    message = run_skill_batch.run_skill_batch_evidence.failure_message(
        "failure", reason, {"targets": [{"session_id": "one"}]}, "github.com/example/dotfiles"
    )
    assert "準備から失敗した工程までの成功を確認する" in message
    assert "子の結果回収、振り返り、報告の同期とsession-review-state finishまで完了する" in message


@pytest.mark.parametrize("resume", [False, True])
@_REAL_REPORT_CPU
def test_child_failure_keeps_scope_unprocessed(tmp_path, resume) -> None:
    """準備後の子回収失敗は具体理由を保存し、対象範囲を未処理のまま保持する。"""
    notes = _notes()
    _target(tmp_path, "one")
    reason = "run-skill-exit-1: 子の結果回収に失敗した"
    log_path = tmp_path / "run-skill.log"
    log_path.write_text("標準エラー: 子の回収失敗\n終了状態: exit code 1\n", encoding="utf-8")

    def execute(args, **kwargs):
        del kwargs
        path = pathlib.Path(args.batch_manifest)
        manifest = session_review.read(path)
        manifest["log_path"] = str(log_path)
        session_review.write(path, manifest)
        args.batch_failure = reason
        return 1

    assert run_skill_batch.dispatch(_args(), execute) == 1
    if resume:
        manifest_path = next((session_review.directory() / "runs").glob("*.json"))
        args = _args("manual")
        args.resume_record = True
        args.run_id = manifest_path.stem
        args.batch_manifest = str(manifest_path)
        assert run_skill_batch.dispatch(args, execute) == 1
    pending = session_review.pending()
    assert len(pending) == 1 and pending[0]["session_id"] == "one"
    assert session_review.previous_scope(pending[0]) is None
    records = [session_review.read(path) for path in (session_review.directory() / "runs").glob("*.json")]
    assert len(records) == 1 and records[0]["status"] == "failed"
    assert len(records[0]["prepared"]) == 1 and not records[0].get("analysis_succeeded")
    assert records[0]["error"] == reason
    body = _failure_awis(notes)[0].read_text(encoding="utf-8")
    assert reason in body
    assert str(log_path) not in body
    assert "標準エラー: 子の回収失敗" in body and "終了状態: exit code 1" in body
    assert "error・targets・prepared" not in body
    assert pathlib.Path(records[0]["log_path"]).read_text(encoding="utf-8") == log_path.read_text(encoding="utf-8")


@_REAL_REPORT_CPU
def test_prepare_failure_awi_close_retries_and_files_new_diagnostic_awi(tmp_path, monkeypatch) -> None:
    """準備失敗の是正AWIが未完了の間は再試行を止め、終了後の自動起動で再試行して再失敗すれば診断付きの新AWIを投入する。"""
    notes = _notes()
    _target(tmp_path, "gone")
    (tmp_path / "gone.jsonl").unlink()
    (tmp_path / "gone.jsonl").mkdir()

    def unexpected(args):
        raise AssertionError("準備できた対象が無いためモデルは起動しない")

    assert run_skill_batch.dispatch(_args(), unexpected) == 1
    assert run_skill_batch.dispatch(_args(), unexpected) == 0  # 未完了AWIの間は準備自体を再試行しない
    assert len(_failure_awis(notes)) == 1
    first = _failure_awis(notes)[0]
    first.write_text(first.read_text(encoding="utf-8").replace("state: inbox\n", "state: adopted\n", 1), encoding="utf-8")
    monkeypatch.setattr(run_skill_batch.time, "time", lambda: datetime.datetime.now(datetime.UTC).timestamp() + 21600)
    assert run_skill_batch.dispatch(_args(), unexpected) == 1
    active = [path for path in _failure_awis(notes) if "state: inbox" in path.read_text(encoding="utf-8")]
    assert len(active) == 1 and "不足:" in active[0].read_text(encoding="utf-8")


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


@pytest.mark.parametrize("other", [False, True])
@_REAL_REPORT_CPU
def test_target_without_record_file_is_dropped_without_failure_report(tmp_path, monkeypatch, capsys, other) -> None:
    """発話せずに終了して記録ファイルが作られなかった対象は、失敗報告と抑止にせず待ちから外し、他の対象は処理する。"""
    notes = _notes()
    if other:
        _target(tmp_path, "one")
    _target(tmp_path, "gone")
    (tmp_path / "gone.jsonl").unlink()
    calls: list[dict] = []

    assert run_skill_batch.dispatch(_args("manual"), _report_and_finish(notes, monkeypatch, calls)) == 0

    assert [[item["session_id"] for item in manifest["targets"]] for manifest in calls] == ([["one"]] if other else [])
    assert not session_review.pending()
    assert not _failure_awis(notes)
    assert "記録ファイルの無い対象を振り返りの待ちから外した: gone" in capsys.readouterr().err


@_REAL_REPORT_CPU
def test_codex_target_without_rollout_waits_until_record_exists(tmp_path, monkeypatch) -> None:
    notes = _notes()
    thread_id = "01a1f1dd-db72-7143-bae6-845204964526"
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    session_review.record(
        {"hook_event_name": "SessionStart", "session_id": thread_id, "cwd": str(tmp_path)},
        host="codex",
        target_repo="https://example.com/team/repo",
    )
    with monkeypatch.context() as hook:
        hook.setattr(session_activity, "host_process", object)
        hook.setattr(run_skill_batch, "weekly_auto_start_due", lambda *_args, **_kwargs: False)
        hook.setattr(run_skill_batch.subprocess, "Popen", lambda *_args, **_kw: pytest.fail("batchを起動した"))
        run_skill_batch.hook_request({"hook_event_name": "SessionEnd", "session_id": thread_id}, host="codex")
    _target(tmp_path, "one")
    calls: list[dict] = []
    execute = _report_and_finish(notes, monkeypatch, calls)

    assert run_skill_batch.dispatch(_args("manual"), execute) == 0
    assert [[item["session_id"] for item in manifest["prepared"]] for manifest in calls] == [["one"]]
    assert [item["session_id"] for item in session_review.pending()] == [thread_id]
    assert not _failure_awis(notes)

    record = codex_home / "sessions/2026/11/19" / f"rollout-2026-11-19T03-33-37-{thread_id}.jsonl"
    record.parent.mkdir(parents=True)
    rows = (
        {"timestamp": "2026-11-19T03:33:37Z", "type": "session_meta", "payload": {"id": thread_id}},
        {
            "timestamp": "2026-11-19T03:33:38Z",
            "type": "event_msg",
            "payload": {"type": "user_message", "message": "遅れて取得できた要求"},
        },
    )
    record.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    assert run_skill_batch.dispatch(_args("manual"), execute) == 0
    assert [item["session_id"] for item in calls[-1]["prepared"]] == [thread_id]
    assert not session_review.pending()
    assert not _failure_awis(notes)


class _ProcessDied(BaseException):
    """実行プロセスの強制終了を模す。batchの失敗処理が捕捉しない例外で、実行記録を実行中のまま残す。"""


@_REAL_REPORT_CPU
def test_interrupted_run_is_retried_once_before_failure_report(tmp_path, monkeypatch) -> None:
    """診断を残さず実行プロセスが終了した回は、1回目は報告せずに再試行し、同じ対象が続けて中断したら失敗として報告する。"""
    notes = _notes()
    _target(tmp_path, "one")

    def die(_args):
        raise _ProcessDied

    with pytest.raises(_ProcessDied):
        run_skill_batch.dispatch(_args("manual"), die)

    with pytest.raises(_ProcessDied):
        run_skill_batch.dispatch(_args("manual"), die)
    assert not _failure_awis(notes)
    assert [item["session_id"] for item in session_review.pending()] == ["one"]
    # 同じ対象の2回目の中断: 失敗として報告し、実行へ進まない。
    calls: list[dict] = []
    assert run_skill_batch.dispatch(_args("manual"), _report_and_finish(notes, monkeypatch, calls)) == 1
    assert not calls
    failures = _failure_awis(notes)
    assert len(failures) == 1
    body = failures[0].read_text(encoding="utf-8")
    assert "interrupted: 実行プロセスが終了し成功を確認できない" in body
    assert "初期要求" not in body
    details = json.loads("\n".join(line[4:] for line in body.splitlines() if line.startswith("    ")))
    assert details["hostname"] == socket.gethostname()
    runs = sorted(
        (session_review.read(path) for path in (session_review.directory() / "runs").glob("*.json")),
        key=lambda item: item["started_at"],
    )
    interruptions = details["failure_diagnostics"]["interruptions"]
    assert [item["run_id"] for item in interruptions] == [run["run_id"] for run in runs]
    for item, run in zip(interruptions, runs, strict=True):
        assert item["hostname"] == socket.gethostname()
        assert item["started_at"] == run["started_at"]
        assert item["started_at"] <= item["prepared_at"] <= item["interrupted_judged_at"]
        assert item["prepared_count"] == 1
        assert item["launcher_pid"] == os.getpid()
        assert item["launcher_alive_at_judgment"] is True
        assert item["model_launched"] is False
        assert item["launch"] == {"status": "起動記録なし（手動実行）"}


@_REAL_REPORT_CPU
def test_interrupted_run_recovers_on_next_start(tmp_path, monkeypatch) -> None:
    """1回の中断の後、次の起動で同じ対象の振り返りが完了し、失敗報告を残さない。"""
    notes = _notes()
    _target(tmp_path, "one")

    def die(_args):
        raise _ProcessDied

    with pytest.raises(_ProcessDied):
        run_skill_batch.dispatch(_args("manual"), die)
    calls: list[dict] = []
    assert run_skill_batch.dispatch(_args("manual"), _report_and_finish(notes, monkeypatch, calls)) == 0
    assert len(calls) == 1 and not session_review.pending()
    assert not _failure_awis(notes)
