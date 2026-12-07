from __future__ import annotations

import argparse
import contextlib
import datetime
import hashlib
import io
import json
import os
import pathlib
import subprocess
import sys
import time
import types
from typing import Any

import filelock
import pytest

from agent_toolkit import hook
from agent_toolkit._atk import orchestrator, run_skill, run_skill_state
from agent_toolkit._atk.wi import add, layout, submit, submit_wait
from agent_toolkit._atk.wi.submit_test import _REQUEST, _call, _defer
from agent_toolkit._atk.wi.submit_test import _notes as _notes
from agent_toolkit._common import diagnostic_process, inherited_venv, process_tree, session_registry, state_paths
from agent_toolkit._testing import git_repository, late_descendant
from agent_toolkit._testing.wi_bodies import UWI_DECISION_FIELDS

_EXECUTOR = """\
import json, os, pathlib, sys, time
from agent_toolkit._atk.wi import submit
mode, run_id = sys.argv[1:]
path = pathlib.Path(os.environ["XDG_STATE_HOME"]) / "agent-toolkit/wi-submit/runs" / run_id / "run.json"
run = json.loads(path.read_text(encoding="utf-8"))
count_path = path.parent / "attempts"
count = int(count_path.read_text()) + 1 if count_path.exists() else 1
count_path.write_text(str(count))
print("executor stdout password=fake-stdout", flush=True)
print("executor stderr token=fake-stderr", file=sys.stderr, flush=True)
(path.parent / "ready").write_text("ready")
if mode == "timeout":
    deadline = time.monotonic() + 120
    while not (path.parent / "executor.release").exists():
        assert time.monotonic() < deadline
        time.sleep(0.01)
concurrent = mode == "concurrent-always" or mode == "concurrent-once" and count == 1
code = 1 if concurrent else 9 if mode == "abnormal" else 0
if not concurrent and mode in {"normal", "concurrent-once"}:
    os.environ["AGENT_TOOLKIT_RUN_SKILL_ID"] = run_id
    submit.finish(submit.Result(run_id=run_id, results=[submit.Disposition(
        request_id=item, status="unnecessary", files=[], reason="隔離シナリオで不要と確定した"
    ) for item in run["request_ids"]]))
(path.parent / "exit.json").write_text(json.dumps({"code": code, "concurrent": concurrent}))
sys.exit(code)
"""


@pytest.mark.cpu_limit(
    1.5,
    reason=(
        "実保存したWIと受付集合を照合し、完了済み処置の上書きを拒否する。同じ実Git保存群の所有CPU最大0.672秒を基準にする。"
    ),
)
def test_finish_checks_execution_set_real_wi_and_preserves_completed_dispositions(notes, monkeypatch):
    root = state_paths.state_dir() / "wi-submit"
    run_id = "a" * 32
    path = root / "runs" / run_id / "run.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "request_ids": ["request-1"],
                "target_repo": _REQUEST["target_repo"],
                "result": None,
            }
        ),
        encoding="utf-8",
    )
    result = submit.Result(
        run_id=run_id,
        results=[
            submit.Disposition(
                request_id="request-1",
                status="reused",
                files=["20261106-120000-001.md"],
                reason="保存済み",
            )
        ],
    )
    with pytest.raises(ValueError, match="対応するrun-skill"):
        submit.finish(result)
    monkeypatch.setenv("AGENT_TOOLKIT_RUN_SKILL_ID", run_id)
    with pytest.raises(ValueError, match="正式WI"):
        submit.finish(result)
    filename = add.add_entries(
        notes,
        messages=[
            "---\nwi_submit_bindings: "
            + json.dumps({run_id: ["request-1"]})
            + "\n---\n確認用の正式WI\n\n## 判断材料\n\n"
            + UWI_DECISION_FIELDS
        ],
        target_repo=_REQUEST["target_repo"],
        source="agent",
        now=datetime.datetime.now(datetime.UTC),
        entry_type="uwi",
        question_type="yes-no",
    )[0]
    result = submit.Result(
        run_id=run_id,
        results=[
            submit.Disposition(
                request_id="request-1",
                status="reused",
                files=[filename],
                reason="保存済み",
            )
        ],
    )
    incomplete = submit.Result(
        run_id=run_id,
        results=[
            submit.Disposition(
                request_id="request-1",
                status="incomplete",
                files=[filename],
                reason="確認UWIの回答待ち",
            )
        ],
    )
    submit.finish(incomplete)
    submit.finish(result)
    submit.finish(result)
    different = result.model_copy(
        update={
            "results": [
                submit.Disposition(
                    request_id="other",
                    status="unnecessary",
                    files=[],
                    reason="不要",
                )
            ]
        }
    )
    with pytest.raises(ValueError, match="受付集合"):
        submit.finish(different)
    changed = result.model_copy(
        update={
            "results": [
                submit.Disposition(
                    request_id="request-1",
                    status="unnecessary",
                    files=[],
                    reason="不要",
                )
            ]
        }
    )
    with pytest.raises(ValueError, match="完了済み"):
        submit.finish(changed)


def _pending(identifier: str) -> None:
    path = state_paths.state_dir() / "wi-submit/requests" / f"{identifier}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "request": dict(_REQUEST, request_id=identifier),
                "run_id": None,
                "owner": None,
                "accepted_at": None,
            }
        ),
        encoding="utf-8",
    )


def _install_executor(tmp_path, monkeypatch, script, mode, wait_for_start):
    driver = tmp_path / "executor.py"
    driver.write_text(script, encoding="utf-8")
    original = submit.process_tree.process_scope
    monkeypatch.setattr(submit.plugin_environment, "prepared_python", lambda *_args, **_kwargs: pathlib.Path(sys.executable))

    @contextlib.contextmanager
    def launch(argv, **kwargs):
        if len(argv) > 3 and argv[1] == "-c" and "relay_diagnostics" in argv[2]:
            argv = argv[3:]
        if argv[1:3] != ["-m", "agent_toolkit._atk.wi.submit"] or argv[-2] != "execute":
            with original(argv, **kwargs) as process:
                yield process
            return
        with original(diagnostic_process.command([sys.executable, str(driver), mode, argv[-1]]), **kwargs) as process:
            wait_for_start(argv[-1], process)
            yield process

    monkeypatch.setattr(submit.process_tree, "process_scope", launch)


@pytest.fixture(name="executor")
def _executor(tmp_path, monkeypatch):
    def install(mode):
        def wait_for_start(run_id, process):
            if mode == "timeout":
                ready = state_paths.state_dir() / "wi-submit/runs" / run_id / "ready"
                deadline = time.monotonic() + 15
                while not ready.exists():
                    assert process.poll() is None
                    assert time.monotonic() < deadline
                    time.sleep(0.01)

        _install_executor(tmp_path, monkeypatch, _EXECUTOR, mode, wait_for_start)

    return install


@pytest.mark.parametrize(
    ("mode", "reason"),
    [
        ("missing", "finish欠落"),
        ("abnormal", "子の異常終了: 9"),
        ("concurrent-always", "排他待ち上限到達（未実行）"),
        ("timeout", "timeout"),
    ],
)
@pytest.mark.cpu_limit(
    1.5, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有thread合計CPUのLinux観測最大0.567秒。"
)
def test_supervisor_records_failure_and_both_streams(notes, monkeypatch, executor, mode, reason):
    executor(mode)
    _pending("request-1")
    monkeypatch.setattr(submit, "WAIT_SECONDS", 0)
    monkeypatch.setattr(submit, "TIMEOUT_SECONDS", 0.05 if mode == "timeout" else 15)
    target = hashlib.sha256(_REQUEST["target_repo"].encode()).hexdigest()
    assert submit.worker(target) == 0
    value = submit.show("request-1")
    run = value["run"]
    assert run["status"] == "failed"
    assert run["failure"] == reason
    assert run["recovery_committed"]
    # pyfltr: allow-comment 失敗は再開AWI 1件だけで引き継ぎ、報告用UWIを出さない。
    entries = [entry.read_text(encoding="utf-8") for entry in layout.iter_entry_paths(notes)]
    assert len(entries) == 1 and "type: awi" in entries[0] and f"wi-submit-recovery@{run['run_id']}" in entries[0]
    assert not session_registry.ProcessIdentity(**run["executor"]).exists()
    folder = pathlib.Path(value["state_file"]).parents[1] / "runs" / run["run_id"]
    assert "fake-stdout" not in (folder / "stdout.log").read_text(encoding="utf-8")
    assert "fake-stderr" not in (folder / "stderr.log").read_text(encoding="utf-8")
    assert "executor stdout" in (folder / "stdout.log").read_text(encoding="utf-8")
    assert "executor stderr" in (folder / "stderr.log").read_text(encoding="utf-8")


@pytest.mark.cpu_limit(
    1.5,
    reason=(
        "実executorの開始前競合だけを再試行し、2要求を報告なしで完了する。同じ実Git保存群の所有CPU最大0.672秒を基準にする。"
    ),
)
def test_same_target_batches_requests_and_retries_only_unstarted_lock_conflict(notes, executor):
    executor("concurrent-once")
    _pending("request-1")
    _pending("request-2")
    target = hashlib.sha256(_REQUEST["target_repo"].encode()).hexdigest()
    assert submit.worker(target) == 0
    one, two = submit.show("request-1"), submit.show("request-2")
    assert one["run"]["run_id"] == two["run"]["run_id"]
    assert one["run"]["status"] == "completed"
    assert {item["request_id"] for item in one["run"]["result"]["results"]} == {"request-1", "request-2"}
    folder = state_paths.state_dir() / "wi-submit/runs" / one["run"]["run_id"]
    assert (folder / "attempts").read_text() == "2"
    assert not one["run"].get("recovery_committed")
    assert not list(layout.iter_entry_paths(notes))


@pytest.mark.cpu_limit(
    1.5,
    reason=(
        "スーパーバイザーの消失を再観測し、同じ再開AWIへ回復して再投入しない。同じ実Git保存群の所有CPU最大0.672秒を基準にする。"
    ),
)
def test_disappeared_supervisor_is_reobserved_without_resubmission(notes, monkeypatch, capsys):
    _defer(monkeypatch)
    with pytest.raises(OSError):
        submit.accept(submit.Request.model_validate(_REQUEST))
    value = submit.show("request-1")
    path = state_paths.state_dir() / "wi-submit/runs" / value["run"]["run_id"] / "run.json"
    run = json.loads(path.read_text(encoding="utf-8"))
    run.update(status="running", owner={"pid": 99999999, "create_time": 1.0})
    path.write_text(json.dumps(run), encoding="utf-8")

    def recover(target, **_kwargs):
        submit.worker(target)

    monkeypatch.setattr(submit, "_launch_worker", recover)
    code, output, error = _call(["--show", "request-1"], capsys)
    assert code == 0, error
    observed = json.loads(output)
    assert observed["run"]["run_id"] == run["run_id"]
    assert observed["run"]["status"] == "failed"
    assert "スーパーバイザーの消失" in observed["run"]["failure"]
    assert observed["run"]["recovery_committed"]
    assert [layout.entry_state_of(entry) for entry in layout.iter_entry_paths(notes)] == ["inbox"]


@pytest.mark.usefixtures("notes")
def test_retention_keeps_incomplete_and_removes_only_old_completed(monkeypatch, executor):
    executor("normal")
    _pending("request-1")
    target = hashlib.sha256(_REQUEST["target_repo"].encode()).hexdigest()
    assert submit.worker(target) == 0
    value = submit.show("request-1")
    assert value["run"]["status"] == "completed"
    root = state_paths.state_dir() / "wi-submit"
    path = root / "runs" / value["run"]["run_id"] / "run.json"
    run = json.loads(path.read_text(encoding="utf-8"))
    launches: list[str] = []
    monkeypatch.setattr(submit, "_launch_worker", launches.append)
    submit.reobserve()
    assert not launches and path.exists()
    run.update(status="failed", recovery_committed=False, owner=None)
    path.write_text(json.dumps(run), encoding="utf-8")
    submit.reobserve()
    assert launches == [target]
    launches.clear()
    run["updated_at"] = time.time() - run_skill.LOG_RETENTION_SECONDS - 1
    _pending("pending-1")
    run.update(status="failed", recovery_committed=True)
    path.write_text(json.dumps(run), encoding="utf-8")
    submit.reobserve()
    assert (root / "requests/request-1.json").exists()
    assert path.exists()
    run.update(status="completed")
    path.write_text(json.dumps(run), encoding="utf-8")
    submit.reobserve()
    assert not (root / "requests/request-1.json").exists()
    assert not path.parent.exists()
    assert (root / "requests/pending-1.json").exists()


@pytest.mark.usefixtures("notes")
def test_popen_success_without_handoff_is_rejected_and_child_reaped(monkeypatch, tmp_path):
    children = []

    def launch(_target, **_kwargs):
        # acceptへ所有権を渡し、所有移管失敗時の停止・回収を検証する。
        child = subprocess.Popen(  # noqa: SIM115  # pylint: disable=consider-using-with
            [sys.executable, "-c", late_descendant.held_source(tmp_path / "handoff.release")],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        children.append(child)
        return child

    monkeypatch.setattr(submit, "_launch_worker", launch)
    monkeypatch.setattr(submit, "HANDOFF_SECONDS", 0)
    try:
        with pytest.raises(TimeoutError, match="所有移管"):
            submit.accept(submit.Request.model_validate(_REQUEST))
        assert children[0].poll() is not None
        value = submit.show("request-1")
        assert value["ticket"] is None
        assert value["run"]["status"] == "failed"
    finally:
        for child in children:
            if child.poll() is None:
                process_tree.stop_process_tree(child)
            child.wait(timeout=10)


@pytest.mark.usefixtures("notes")
def test_stable_cwd_keeps_run_skill_exclusion_for_same_repository(tmp_path, monkeypatch):
    product = tmp_path / "product"
    git_repository.init_repository(product)
    git_repository.run_git(product, "remote", "add", "origin", _REQUEST["target_repo"])
    stable = tmp_path / "stable"
    stable.mkdir()
    args = argparse.Namespace(
        skill=submit.SKILL,
        args=None,
        launch=submit._LAUNCH,  # pylint: disable=protected-access
        target_repo=_REQUEST["target_repo"],
        work_dir=str(stable),
        timeout=1,
        lock_timeout=0,
        resume=None,
    )
    monkeypatch.setattr(orchestrator, "resolve_specs", lambda **_kwargs: [("codex", "fake", "low")])
    # 実際の既存ロックを保持した利用側を用意し、公開dispatchの排他結果を確認する。
    with filelock.FileLock(str(run_skill._lock_path(product, submit.SKILL))):  # pylint: disable=protected-access
        assert run_skill.dispatch(args) == run_skill.CONCURRENT_EXIT_CODE
    assert getattr(args, "run_skill_concurrent", False)


@pytest.mark.usefixtures("notes")
def test_run_skill_log_sweep_keeps_submission_until_completed_retention(tmp_path, monkeypatch):
    _defer(monkeypatch)
    with pytest.raises(OSError):
        submit.accept(submit.Request.model_validate(_REQUEST))
    run_id = submit.show("request-1")["run"]["run_id"]
    run_path = state_paths.state_dir() / "wi-submit/runs" / run_id / "run.json"
    run = json.loads(run_path.read_text(encoding="utf-8"))
    logs = state_paths.state_dir() / "run-skill"
    logs.mkdir()
    old = logs / "protected.log"
    old.write_text("モデル起動前失敗の診断", encoding="utf-8")
    expired = time.time() - run_skill.LOG_RETENTION_SECONDS - 1
    os.utime(old, (expired, expired))
    run["run_skill_logs"] = [str(old)]
    run_path.write_text(json.dumps(run), encoding="utf-8")
    stable = tmp_path / "stable"
    stable.mkdir()
    args = argparse.Namespace(
        skill=submit.SKILL,
        args=None,
        launch=submit._LAUNCH,  # pylint: disable=protected-access
        target_repo=_REQUEST["target_repo"],
        work_dir=str(stable),
        timeout=1,
        resume=None,
    )
    monkeypatch.setattr(orchestrator, "resolve_specs", lambda **_kwargs: [("codex", "fake", "low")])
    with filelock.FileLock(
        str(
            run_skill._lock_path(  # pylint: disable=protected-access
                stable,
                submit.SKILL,
                target_repo=_REQUEST["target_repo"],
            )
        )
    ):
        assert run_skill.dispatch(args) == run_skill.CONCURRENT_EXIT_CODE
        assert old.exists()
        run.update(status="completed", updated_at=expired)
        run_path.write_text(json.dumps(run), encoding="utf-8")
        assert run_skill.dispatch(args) == run_skill.CONCURRENT_EXIT_CODE
    assert not old.exists()


@pytest.mark.parametrize(("event", "module"), [("SessionStart", "rules_context"), ("SessionEnd", "session_end_cleanup")])
def test_existing_hook_events_reobserve_submissions(monkeypatch, event, module):
    calls = []

    def observe(**_kwargs):
        calls.append(event)

    monkeypatch.setattr(submit, "reobserve", observe)
    payload = json.dumps({"hook_event_name": event, "session_id": "test-submission-hook", "source": "startup"}).encode()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload)))
    assert hook.main([module]) == 0
    assert calls == [event]


@pytest.mark.usefixtures("notes")
@pytest.mark.parametrize("previous_launch", ["none", "git-required", "uncertain"])
def test_public_resume_of_unstarted_request_keeps_execution_and_accepts_handoff(monkeypatch, capsys, executor, previous_launch):
    _defer(monkeypatch)
    with pytest.raises(OSError):
        submit.accept(submit.Request.model_validate(_REQUEST))
    original = submit.show("request-1")["run"]["run_id"]
    if previous_launch != "none":
        old_work = submit._run_path(original).parent
        log = state_paths.state_dir() / "run-skill" / "old-launch.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        diagnosis = (
            "Not inside a trusted directory and --skip-git-repo-check was not specified."
            if previous_launch == "git-required"
            else "Unknown failure"
        )
        log.write_text(f"実行識別子: {original}\n[stderr] {diagnosis}\n終了状態: exit code 1\n", encoding="utf-8")
        run_skill_state.save(
            run_skill_state.RunRecord(
                input=run_skill_state.StartupInput(
                    skill=submit.SKILL,
                    run_id=original,
                    arguments=None,
                    mode=None,
                    free_text=None,
                    accepted_scopes=[submit.SKILL],
                    target_repo=_REQUEST["target_repo"],
                    batch_manifest=None,
                ),
                work_dir=old_work,
                log_path=log,
                engine="codex",
                model="model",
                effort="medium",
                session_id=None,
                connection=None,
                remaining=30.0,
            )
        )
    executor("normal")

    class Finished:
        def poll(self):
            return 0

    def launch(target, **_kwargs):
        submit.worker(target)
        return Finished()

    monkeypatch.setattr(submit, "_launch_worker", launch)
    code, output, error = _call(["--resume", "request-1"], capsys)
    if previous_launch == "uncertain":
        assert code == 1
        assert "元会話または残時間が不足する" in error
        saved = submit.show("request-1")["run"]
        assert saved["run_id"] == original
        assert not saved.get("resume_requested")
        return
    assert code == 0, error
    result = json.loads(output)
    assert result["run"]["run_id"] == original
    assert result["run"]["status"] == "completed"
    assert result["ticket_verified"]


@pytest.mark.usefixtures("notes")
def test_submission_dispatch_uses_its_own_git_worktree(monkeypatch):
    _defer(monkeypatch)
    with pytest.raises(OSError):
        submit.accept(submit.Request.model_validate(_REQUEST))
    run_id = submit.show("request-1")["run"]["run_id"]

    def dispatch(args: argparse.Namespace) -> int:
        cwd = pathlib.Path(args.work_dir)
        assert cwd.parent == submit._run_path(run_id).parent
        root = git_repository.run_git(cwd, "rev-parse", "--show-toplevel").stdout.strip()
        assert cwd.resolve() == pathlib.Path(root).resolve()
        assert args.target_repo == _REQUEST["target_repo"]
        assert args.run_id == run_id
        assert args.resume is None
        return 0

    monkeypatch.setattr(submit, "_register_runtime_use", lambda: None)
    monkeypatch.setattr(run_skill, "dispatch", dispatch)
    assert submit._execute(run_id) == 0


@pytest.mark.usefixtures("notes")
def test_statusline_projection_follows_the_public_wait(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "submitter")
    _defer(monkeypatch)
    with pytest.raises(OSError):
        submit.accept(submit.Request.model_validate(_REQUEST))
    run = submit.show("request-1")["run"]
    path = submit._run_path(run["run_id"])
    submit._write(path, {**run, "status": "running"})
    log_path = tmp_path / "run-skill.log"
    projection = submit_wait.path(run["run_id"])

    def dispatch(args: argparse.Namespace) -> int:
        detail = {"candidate": "claude:opus/high", "log_path": str(log_path)}
        before = time.time()
        args.observe_start("usage_limit_wait", {**detail, "limit_type": "five_hour", "wait_seconds": 3600})
        code, out, err = _call(["--show", "request-1"], capsys)
        assert code == 0, err
        waiting = json.loads(out)["run"]
        assert waiting["status"] == "waiting"
        reason = waiting["wait"]
        assert reason["reason"] == "usage_limit"
        assert reason["candidate"] == "claude:opus/high"
        assert reason["limit_type"] == "five_hour"
        assert pathlib.Path(reason["log_path"]) == log_path
        saved = json.loads(projection.read_text(encoding="utf-8"))
        assert saved["id"] == reason["id"]
        assert saved["submitters"] == ["submitter"]
        assert before + 3600 <= datetime.datetime.fromisoformat(saved["resumes_at"]).timestamp() <= time.time() + 3600
        assert "submitters" not in reason
        args.observe_start("resumed", detail)
        assert not projection.exists()
        return 0

    monkeypatch.setattr(submit, "_register_runtime_use", lambda: None)
    monkeypatch.setattr(run_skill, "dispatch", dispatch)
    assert submit._execute(run["run_id"]) == 0
    assert submit.show("request-1")["run"]["status"] == "running"


def _save_bound_uwi(notes, run_id, title):
    return add.add_entries(
        notes,
        messages=[
            "---\nwi_submit_bindings: "
            + json.dumps({run_id: ["request-1"]})
            + f"\n---\n{title}\n\n## 判断材料\n\n"
            + UWI_DECISION_FIELDS
        ],
        target_repo=_REQUEST["target_repo"],
        source="agent",
        now=datetime.datetime.now(datetime.UTC),
        entry_type="uwi",
        question_type="yes-no",
    )[0]


@pytest.mark.cpu_limit(
    1.5,
    reason=("実保存したWIを公開showで照会し、未完了処置の再実行を拒否する。同じ実Git保存群の所有CPU最大0.672秒を基準にする。"),
)
def test_public_show_recovers_saved_wi_before_finish_and_same_report(notes, monkeypatch, capsys):
    _defer(monkeypatch)
    with pytest.raises(OSError):
        submit.accept(submit.Request.model_validate(_REQUEST))
    run_id = submit.show("request-1")["run"]["run_id"]
    filename = _save_bound_uwi(notes, run_id, "保存済みの処置")
    code, output, error = _call(["--show", "request-1"], capsys)
    assert code == 0, error
    value = json.loads(output)
    assert value["saved_wi_bindings"] == [{"filename": filename, "request_ids": ["request-1"]}]
    assert value["run"]["result"] is None
    assert "起動機能" in value["reobserve_error"]
    code, _output, error = _call(["--resume", "request-1"], capsys)
    assert code == 1
    assert "保存済み処置" in error


@pytest.mark.cpu_limit(
    1.5,
    reason=("実保存した未回答UWIを保持し、受付の再開だけを拒否する。同じ実Git保存群の所有CPU最大0.672秒を基準にする。"),
)
def test_incomplete_submission_waits_for_confirmation_answer(notes, monkeypatch, capsys):
    _defer(monkeypatch)
    with pytest.raises(OSError):
        submit.accept(submit.Request.model_validate(_REQUEST))
    run_id = submit.show("request-1")["run"]["run_id"]
    filename = _save_bound_uwi(notes, run_id, "確認が必要")
    monkeypatch.setenv("AGENT_TOOLKIT_RUN_SKILL_ID", run_id)
    submit.finish(
        submit.Result(
            run_id=run_id,
            results=[
                submit.Disposition(
                    request_id="request-1",
                    status="incomplete",
                    files=[filename],
                    reason="確認UWI回答待ち",
                )
            ],
        )
    )
    code, _output, error = _call(["--resume", "request-1"], capsys)
    assert code == 1
    assert "未回答" in error
    assert submit.show("request-1")["run"]["result"]["results"][0]["files"] == [filename]


@pytest.mark.usefixtures("notes")
@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_worker_launch_uses_hidden_console_on_windows(monkeypatch, platform: str) -> None:
    """独立workerのWindows起動は非表示コンソールを使い、子孫に可視ウィンドウを作らせない。"""
    observed: list[dict[str, Any]] = []

    def capture(argv: list[str], **kwargs: Any) -> object:
        del argv
        observed.append(kwargs)
        return object()

    monkeypatch.setattr(submit, "sys", types.SimpleNamespace(platform=platform))
    monkeypatch.setattr(submit.plugin_environment, "prepared_python", lambda *_args, **_kwargs: pathlib.Path(sys.executable))
    monkeypatch.setattr(submit.subprocess, "Popen", capture)
    submit._launch_worker("target")  # pylint: disable=protected-access
    flags = observed[0]["creationflags"]
    if platform == "win32":
        # Win32のDETACHED_PROCESS=0x8、CREATE_NO_WINDOW=0x08000000、CREATE_NEW_PROCESS_GROUP=0x200。
        assert flags & 0x00000008 == 0
        assert flags & 0x08000000
        assert flags & 0x00000200
        assert observed[0]["start_new_session"] is False
    else:
        assert flags == 0
        assert observed[0]["start_new_session"] is True


@pytest.mark.usefixtures("notes")
@pytest.mark.parametrize("caller", ["/caller/site", None])
def test_worker_launch_restores_caller_pythonpath_for_descendants(monkeypatch, caller: str | None) -> None:
    observed: list[dict[str, str]] = []

    def capture(argv: list[str], **kwargs: Any) -> object:
        del argv
        observed.append(kwargs["env"])
        return object()

    if caller is None:
        monkeypatch.delenv("PYTHONPATH", raising=False)
    else:
        monkeypatch.setenv("PYTHONPATH", caller)
    monkeypatch.delenv(inherited_venv.LAUNCH_RESTORE_KEY, raising=False)
    monkeypatch.setattr(submit.plugin_environment, "prepared_python", lambda *_args, **_kwargs: pathlib.Path(sys.executable))
    monkeypatch.setattr(submit.subprocess, "Popen", capture)
    submit._launch_worker("target")  # pylint: disable=protected-access
    worker = dict(observed[0])
    assert worker["PYTHONPATH"] == str(pathlib.Path(submit.__file__).resolve().parents[3])
    # 受け取ったworkerの起動部分（plugin_root.main）は、自分の環境の値を呼出元として記録を重ねる。  pyfltr: allow-comment
    worker["PYTHONPATH"] = "/plugin/root"
    inherited_venv.record_launch_value(worker, "PYTHONPATH", observed[0]["PYTHONPATH"])
    inherited_venv.restore_launch_environment(worker)
    assert worker.get("PYTHONPATH") == caller
