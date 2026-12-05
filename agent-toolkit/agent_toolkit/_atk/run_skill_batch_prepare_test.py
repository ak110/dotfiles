"""振り返りのbatchの準備の失敗・対象の除外・中断からの復帰を検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import socket
import sys

import pytest

from agent_toolkit._atk import config, run_script, run_skill_batch, run_skill_batch_hook, run_skill_batch_test
from agent_toolkit._atk.wi import add, frontmatter, layout
from agent_toolkit._common import session_activity, session_review
from agent_toolkit._testing import late_descendant
from agent_toolkit._testing.run_skill_support import prepare_and_record_batch_analysis
from agent_toolkit._testing.wi_bodies import UWI_DECISION_FIELDS


@pytest.fixture(autouse=True)
def _isolate_session_inputs(monkeypatch):
    monkeypatch.setenv(session_review.LAUNCH_ENV, "f" * 32)
    monkeypatch.delenv(session_review.LAUNCH_ENV, raising=False)

    monkeypatch.setattr(session_activity, "host_processes", lambda: ())


def test_config_boolean_contract() -> None:
    assert config.resolve_mutable_setting("session_review_auto_start") == "true"
    config.save_mutable_settings({"session_review_auto_start": "false"})
    assert config.resolve_mutable_setting("session_review_auto_start") == "false"
    with pytest.raises(ValueError, match="true, false"):
        config.save_mutable_settings({"session_review_auto_start": "yes"})


@run_skill_batch_test._REAL_REPORT_CPU
def test_failure_awi_close_releases_failed_target(tmp_path, monkeypatch) -> None:
    notes = run_skill_batch_test._notes()
    run_skill_batch_test._target(tmp_path, "one")
    calls = []

    def fail(args):
        calls.append(args)
        return 124

    assert run_skill_batch.dispatch(run_skill_batch_test._args(), fail) == 124
    assert run_skill_batch.dispatch(run_skill_batch_test._args(), fail) == 0
    assert len(calls) == 1
    report = next(layout.iter_entry_paths(notes))
    text = report.read_text(encoding="utf-8")
    report.write_text(text.replace("state: inbox\n", "state: adopted\n", 1), encoding="utf-8")
    monkeypatch.setattr(run_skill_batch.time, "time", lambda: datetime.datetime.now(datetime.UTC).timestamp() + 21600)
    assert run_skill_batch.dispatch(run_skill_batch_test._args(), fail) == 124
    assert len(calls) == 2
    assert len(list(layout.iter_entry_paths(notes))) == 2


@run_skill_batch_test._REAL_REPORT_CPU
def test_batch_uses_most_common_repo_and_unknown_repo_fallback(tmp_path) -> None:
    notes = run_skill_batch_test._notes()
    for name in ("one", "two"):
        run_skill_batch_test._target(tmp_path, name, "https://example.com/team/most")
    run_skill_batch_test._target(tmp_path, "three", "https://example.com/team/other")
    observed = []

    def fail(args):
        observed.append(args.target_repo)
        return 124

    assert run_skill_batch.dispatch(run_skill_batch_test._args(), fail) == 124
    assert observed == ["https://example.com/team/most"]
    for path in (session_review.directory() / "pending").glob("*.json"):
        path.unlink()
    run_skill_batch_test._target(tmp_path, "unknown", None)
    assert run_skill_batch.dispatch(run_skill_batch_test._args("manual"), fail) == 124
    assert observed[-1] == json.loads((run_skill_batch.PLUGIN_ROOT / ".claude-plugin/plugin.json").read_text())["repository"]
    assert len(list(layout.iter_entry_paths(notes))) == 2


@run_skill_batch_test._REAL_REPORT_CPU
def test_orphan_executor_prevents_new_model_before_pid_publish(tmp_path: pathlib.Path) -> None:
    path = session_review.directory() / "runs" / "orphan.json"
    manifest = {"run_id": "orphan", "manifest_path": str(path), "status": "running", "targets": [], "prepared": []}
    session_review.write(path, manifest)
    old_prompt = f'<atk-auto source="run-skill" kind="goal">\n目的\n</atk-auto>\nbatch manifest: {path}'
    with late_descendant.held_process(tmp_path, old_prompt) as child:
        try:

            def unexpected(args):
                raise AssertionError("生存中の子と重複して起動しない")

            assert run_skill_batch.dispatch(run_skill_batch_test._args(), unexpected) == 1
        finally:
            child.terminate()
            child.wait(timeout=10)


@run_skill_batch_test._REAL_REPORT_CPU
def test_prepare_failure_isolates_target_and_runs_model_for_rest(tmp_path, monkeypatch) -> None:
    """1対象の準備失敗でも残りの対象でモデルを起動し、失敗対象だけを配布元への是正AWIとともに待ちへ残す。"""
    notes = run_skill_batch_test._notes()
    run_skill_batch_test._target(tmp_path, "one")
    run_skill_batch_test._target(tmp_path, "bad")
    run_skill_batch_test._fail_prepare_for(monkeypatch, {"bad"})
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

    assert run_skill_batch.dispatch(run_skill_batch_test._args(), execute) == 1
    assert calls == [["one"]]
    assert [target["session_id"] for target in session_review.pending()] == ["bad"]
    failures = run_skill_batch_test._failure_awis(notes)
    assert len(failures) == 1
    data, body = frontmatter.parse_frontmatter(failures[0].read_text(encoding="utf-8")) or ({}, "")

    assert data["type"] == "awi" and data["source"] == "session-review"
    assert data["target_repo"] == run_skill_batch.repo.resolve_repo_id(
        json.loads((run_skill_batch.PLUGIN_ROOT / ".claude-plugin/plugin.json").read_text())["repository"]
    )
    assert '"session_id": "bad"' in body and "## 完成条件" in body
    assert '"session_id": "one"' not in body


@run_skill_batch_test._REAL_REPORT_CPU
def test_manual_prepare_failure_does_not_retry_same_target(tmp_path, monkeypatch) -> None:
    """失敗中の対象も選ぶ手動実行で、同じ呼び出しの中では準備の失敗を繰り返さない。"""
    run_skill_batch_test._notes()
    run_skill_batch_test._target(tmp_path, "bad")
    calls = run_skill_batch_test._fail_prepare_for(monkeypatch, {"bad"})

    def unexpected(args):
        raise AssertionError("準備できた対象が無いためモデルは起動しない")

    assert run_skill_batch.dispatch(run_skill_batch_test._args("manual"), unexpected) == 1
    assert calls == ["bad"]
    assert session_review.pending()


@run_skill_batch_test._REAL_REPORT_CPU
def test_prepare_failure_diagnostic_reaches_run_record_and_awi(tmp_path) -> None:
    """prepareがstderrへ出す不足項目と詳細を、失敗理由としてrun記録と配布元への是正AWIへ残す。"""
    notes = run_skill_batch_test._notes()
    run_skill_batch_test._target(tmp_path, "gone")
    (tmp_path / "gone.jsonl").unlink()
    (tmp_path / "gone.jsonl").mkdir()

    def unexpected(args):
        raise AssertionError("準備できた対象が無いためモデルは起動しない")

    assert run_skill_batch.dispatch(run_skill_batch_test._args(), unexpected) == 1
    records = [session_review.read(path) for path in (session_review.directory() / "runs").glob("*.json")]
    errors = [record["error"] for record in records if record.get("error")]
    assert len(errors) == 1 and "不足:" in errors[0]
    failures = run_skill_batch_test._failure_awis(notes)
    assert len(failures) == 1
    failure = failures[0].read_text(encoding="utf-8")
    assert "不足:" in failure
    assert all(not record.get("log_path") for record in records)
    assert '"stage": "prepare-or-state"' in failure and '"record_state":' in failure
    assert "実行ログの終了状態" not in failure


def test_prepare_success_keeps_json_and_forwards_stderr(tmp_path, monkeypatch, capsys) -> None:
    run_skill_batch_test._target(tmp_path, "one")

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
@run_skill_batch_test._REAL_REPORT_CPU
def test_prepare_exit_two_preserves_both_diagnostic_streams(tmp_path, monkeypatch, detail) -> None:
    """準備の失敗原因と次操作を、batchの失敗記録と是正AWIまで保持する。"""
    notes = run_skill_batch_test._notes()
    run_skill_batch_test._target(tmp_path, "one")

    def dispatch(args, **kwargs):
        del args, kwargs
        print(f"不足: {detail}。次の操作: 対象入力を確認する", file=sys.stderr)
        print("対象入力の補足")
        return 2

    def unexpected(args, **kwargs):
        del args, kwargs
        raise AssertionError("準備失敗時にモデルを起動しない")

    monkeypatch.setattr(run_skill_batch.run_script, "dispatch", dispatch)
    assert run_skill_batch.dispatch(run_skill_batch_test._args(), unexpected) == 1
    records = [session_review.read(path) for path in (session_review.directory() / "runs").glob("*.json")]
    errors = [record["error"] for record in records if record.get("error")]
    assert len(errors) == 1
    body = run_skill_batch_test._failure_awis(notes)[0].read_text(encoding="utf-8")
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
@run_skill_batch_test._REAL_REPORT_CPU
def test_child_failure_keeps_scope_unprocessed(tmp_path, resume) -> None:
    """準備後の子回収失敗は具体理由を保存し、対象範囲を未処理のまま保持する。"""
    notes = run_skill_batch_test._notes()
    run_skill_batch_test._target(tmp_path, "one")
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

    assert run_skill_batch.dispatch(run_skill_batch_test._args(), execute) == 1
    if resume:
        manifest_path = next((session_review.directory() / "runs").glob("*.json"))
        args = run_skill_batch_test._args("manual")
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
    body = run_skill_batch_test._failure_awis(notes)[0].read_text(encoding="utf-8")
    assert reason in body
    assert str(log_path) not in body
    assert "標準エラー: 子の回収失敗" in body and "終了状態: exit code 1" in body
    assert "error・targets・prepared" not in body
    assert pathlib.Path(records[0]["log_path"]).read_text(encoding="utf-8") == log_path.read_text(encoding="utf-8")


@run_skill_batch_test._REAL_REPORT_CPU
def test_prepare_failure_awi_close_retries_and_files_new_diagnostic_awi(tmp_path, monkeypatch) -> None:
    """準備失敗の是正AWIが未完了の間は再試行を止め、終了後の自動起動で再試行して再失敗すれば診断付きの新AWIを投入する。"""
    notes = run_skill_batch_test._notes()
    run_skill_batch_test._target(tmp_path, "gone")
    (tmp_path / "gone.jsonl").unlink()
    (tmp_path / "gone.jsonl").mkdir()

    def unexpected(args):
        raise AssertionError("準備できた対象が無いためモデルは起動しない")

    assert run_skill_batch.dispatch(run_skill_batch_test._args(), unexpected) == 1
    assert run_skill_batch.dispatch(run_skill_batch_test._args(), unexpected) == 0  # 未完了AWIの間は準備自体を再試行しない
    assert len(run_skill_batch_test._failure_awis(notes)) == 1
    first = run_skill_batch_test._failure_awis(notes)[0]
    first.write_text(first.read_text(encoding="utf-8").replace("state: inbox\n", "state: adopted\n", 1), encoding="utf-8")
    monkeypatch.setattr(run_skill_batch.time, "time", lambda: datetime.datetime.now(datetime.UTC).timestamp() + 21600)
    assert run_skill_batch.dispatch(run_skill_batch_test._args(), unexpected) == 1
    active = [path for path in run_skill_batch_test._failure_awis(notes) if "state: inbox" in path.read_text(encoding="utf-8")]
    assert len(active) == 1 and "不足:" in active[0].read_text(encoding="utf-8")


@pytest.mark.parametrize("other", [False, True])
@run_skill_batch_test._REAL_REPORT_CPU
def test_target_without_record_file_is_dropped_without_failure_report(tmp_path, monkeypatch, capsys, other) -> None:
    """発話せずに終了して記録ファイルが作られなかった対象は、失敗報告と抑止にせず待ちから外し、他の対象は処理する。"""
    notes = run_skill_batch_test._notes()
    if other:
        run_skill_batch_test._target(tmp_path, "one")
    run_skill_batch_test._target(tmp_path, "gone")
    (tmp_path / "gone.jsonl").unlink()
    calls: list[dict] = []

    assert (
        run_skill_batch.dispatch(
            run_skill_batch_test._args("manual"), run_skill_batch_test._report_and_finish(notes, monkeypatch, calls)
        )
        == 0
    )

    assert [[item["session_id"] for item in manifest["targets"]] for manifest in calls] == ([["one"]] if other else [])
    assert not session_review.pending()
    assert not run_skill_batch_test._failure_awis(notes)
    assert "記録ファイルの無い対象を振り返りの待ちから外した: gone" in capsys.readouterr().err


@run_skill_batch_test._REAL_REPORT_CPU
def test_codex_target_without_rollout_waits_until_record_exists(tmp_path, monkeypatch) -> None:
    notes = run_skill_batch_test._notes()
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
        run_skill_batch_hook.hook_request({"hook_event_name": "SessionEnd", "session_id": thread_id}, host="codex")
    run_skill_batch_test._target(tmp_path, "one")
    calls: list[dict] = []
    execute = run_skill_batch_test._report_and_finish(notes, monkeypatch, calls)

    assert run_skill_batch.dispatch(run_skill_batch_test._args("manual"), execute) == 0
    assert [[item["session_id"] for item in manifest["prepared"]] for manifest in calls] == [["one"]]
    assert [item["session_id"] for item in session_review.pending()] == [thread_id]
    assert not run_skill_batch_test._failure_awis(notes)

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
    assert run_skill_batch.dispatch(run_skill_batch_test._args("manual"), execute) == 0
    assert [item["session_id"] for item in calls[-1]["prepared"]] == [thread_id]
    assert not session_review.pending()
    assert not run_skill_batch_test._failure_awis(notes)


class _ProcessDied(BaseException):
    """実行プロセスの強制終了を模す。batchの失敗処理が捕捉しない例外で、実行記録を実行中のまま残す。"""


@run_skill_batch_test._REAL_REPORT_CPU
def test_interrupted_run_is_retried_once_before_failure_report(tmp_path, monkeypatch) -> None:
    """診断を残さず実行プロセスが終了した回は、1回目は報告せずに再試行し、同じ対象が続けて中断したら失敗として報告する。"""
    notes = run_skill_batch_test._notes()
    run_skill_batch_test._target(tmp_path, "one")

    def die(_args):
        raise _ProcessDied

    with pytest.raises(_ProcessDied):
        run_skill_batch.dispatch(run_skill_batch_test._args("manual"), die)

    with pytest.raises(_ProcessDied):
        run_skill_batch.dispatch(run_skill_batch_test._args("manual"), die)
    assert not run_skill_batch_test._failure_awis(notes)
    assert [item["session_id"] for item in session_review.pending()] == ["one"]
    # 同じ対象の2回目の中断: 失敗として報告し、実行へ進まない。
    calls: list[dict] = []
    assert (
        run_skill_batch.dispatch(
            run_skill_batch_test._args("manual"), run_skill_batch_test._report_and_finish(notes, monkeypatch, calls)
        )
        == 1
    )
    assert not calls
    failures = run_skill_batch_test._failure_awis(notes)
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


@run_skill_batch_test._REAL_REPORT_CPU
def test_interrupted_run_recovers_on_next_start(tmp_path, monkeypatch) -> None:
    """1回の中断の後、次の起動で同じ対象の振り返りが完了し、失敗報告を残さない。"""
    notes = run_skill_batch_test._notes()
    run_skill_batch_test._target(tmp_path, "one")

    def die(_args):
        raise _ProcessDied

    with pytest.raises(_ProcessDied):
        run_skill_batch.dispatch(run_skill_batch_test._args("manual"), die)
    calls: list[dict] = []
    assert (
        run_skill_batch.dispatch(
            run_skill_batch_test._args("manual"), run_skill_batch_test._report_and_finish(notes, monkeypatch, calls)
        )
        == 0
    )
    assert len(calls) == 1 and not session_review.pending()
    assert not run_skill_batch_test._failure_awis(notes)
