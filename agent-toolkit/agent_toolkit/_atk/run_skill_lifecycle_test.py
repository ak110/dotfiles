from __future__ import annotations

import argparse
import contextlib
import json
import os
import pathlib
import subprocess
import sys
import textwrap
import time
import types
import typing

import filelock
import psutil
import pytest

from agent_toolkit._atk import run_skill, run_skill_batch, run_skill_state
from agent_toolkit._atk.managed_temp import sweep
from agent_toolkit._common import process_tree, reclaim_records, session_activity, session_review
from agent_toolkit._testing import git_repository, helpers, late_descendant, process_state, subprocess_diagnostics
from agent_toolkit._testing.run_skill_support import _engine_env, _Env, _log_files, _records, _run, set_orchestrate_environment

pytestmark = pytest.mark.usefixtures("own_process_tree")

__all__ = ["_engine_env"]


def test_batch_log_path_update_uses_the_sweep_lock(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = session_review.directory() / "runs" / "test.json"
    manifest.parent.mkdir(parents=True)
    original = {"status": "running", "prepared": [{"scope_path": str(tmp_path / "scope")}]}
    session_review.write(manifest, original)
    read, write = session_review.read, session_review.write
    other_owner = filelock.FileLock(session_review.directory() / "state.lock", timeout=0)

    def assert_locked() -> None:
        with pytest.raises(filelock.Timeout), other_owner:
            pytest.fail("実行記録の更新中に別の回収処理がロックを取得した")

    def read_locked(path: pathlib.Path) -> dict[str, typing.Any]:
        assert path == manifest
        assert_locked()
        return read(path)

    def write_locked(path: pathlib.Path, value: dict[str, typing.Any]) -> None:
        assert path == manifest
        assert_locked()
        write(path, value)

    monkeypatch.setattr(session_review, "read", read_locked)
    monkeypatch.setattr(session_review, "write", write_locked)
    monkeypatch.setattr(run_skill, "_dispatch_with_log", lambda *_args: 0)
    args = argparse.Namespace(batch_manifest=str(manifest), skill="review-session", args=[])
    assert run_skill._dispatch_in_environment(args) == 0
    assert read(manifest) == {**original, "log_path": str(args.log_path)}


@pytest.mark.parametrize("resume", [False, True], ids=["fresh", "resume"])
@pytest.mark.parametrize("release_during_dispatch", [False, True], ids=["held", "released"])
def test_sweep_lock_does_not_stop_batch_dispatch(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, *, resume: bool, release_during_dispatch: bool
) -> None:
    manifest = session_review.directory() / "runs" / "test.json"
    manifest.parent.mkdir(parents=True)
    original = {"status": "running", "prepared": [{"scope_path": str(tmp_path / "scope")}]}
    session_review.write(manifest, original)
    owner = filelock.FileLock(session_review.directory() / "state.lock", timeout=0)
    args = argparse.Namespace(batch_manifest=str(manifest), skill="review-session", args=[])
    if resume:
        args.resume_record = types.SimpleNamespace(log_path=tmp_path / "resume.log")
    dispatched: list[pathlib.Path] = []

    def execute(_args, _record, log, log_path, _progress) -> int:
        assert owner.is_locked
        assert session_review.read(manifest) == original
        dispatched.append(log_path)
        if release_during_dispatch:
            session_review.write(manifest, {**original, "status": "resolved"})
            owner.release()
        log.write("child executed\n")
        return 0

    monkeypatch.setattr(run_skill, "_dispatch_with_log", execute)
    with owner:
        assert run_skill._dispatch_in_environment(args) == 0
    assert dispatched == [args.log_path]
    if resume:
        assert args.log_path == args.resume_record.log_path
    assert "child executed" in args.log_path.read_text(encoding="utf-8")
    if release_during_dispatch:
        assert session_review.read(manifest) == {**original, "status": "resolved", "log_path": str(args.log_path)}
    else:
        assert session_review.read(manifest) == original


@pytest.mark.parametrize("retry", ["normal", "explicit"])
@pytest.mark.parametrize("contention", ["before-analysis", "at-launch"])
def test_batch_defers_before_spawn_and_retries_same_run(
    engine_env: _Env, tmp_path, monkeypatch, capsys, retry, contention
) -> None:
    if os.name == "nt":
        popen = subprocess.Popen

        def run_engine_script(argv, *args, **kwargs):
            if isinstance(argv, (list, tuple)) and argv and argv[0] in {"claude", "codex"}:
                argv = [sys.executable, str(engine_env.bin_dir / argv[0]), *argv[1:]]
            return popen(argv, *args, **kwargs)

        monkeypatch.setattr(subprocess, "Popen", run_engine_script)
    transcript = tmp_path / "pending.jsonl"
    transcript.write_text('{"type":"user","message":{"role":"user","content":"テスト"}}\n', encoding="utf-8")
    session_review.record(
        {
            "hook_event_name": "SessionStart",
            "session_id": "pending",
            "transcript_path": str(transcript),
            "cwd": str(engine_env.repo),
        },
        host="claude",
        target_repo="https://example.com/team/repo",
    )
    cli = ["--timeout", "60", "--args", "batch", "agent-toolkit:review-session"]
    enter = run_skill_batch.launch_access
    lock = filelock.FileLock(session_review.directory() / "state.lock", timeout=0)
    record_executor = run_skill_batch.record_executor

    @contextlib.contextmanager
    def contested(path):
        with lock, enter(path) as admitted:
            assert not admitted
            yield admitted

    original_prepare = session_review.BatchWriter.prepare
    original_live = run_skill_batch.execution_live

    def prepare_then_contend(self, *args, **kwargs):
        prepared = original_prepare(self, *args, **kwargs)
        lock.acquire()
        return prepared

    def inspect_then_contend(manifest):
        live = original_live(manifest)
        if not lock.is_locked:
            lock.acquire()
        return live

    if contention == "at-launch":
        monkeypatch.setattr(run_skill_batch, "launch_access", contested)
    else:
        monkeypatch.setattr(session_review.BatchWriter, "prepare", prepare_then_contend)
    code, _out, error = _run(cli, capsys)
    if contention == "before-analysis":
        lock.release()
        monkeypatch.setattr(session_review.BatchWriter, "prepare", original_prepare)
        monkeypatch.setattr(run_skill_batch, "execution_live", inspect_then_contend)
    assert code == 1 and _out == ""
    assert error.startswith("警告: 回収と重なったため振り返りの起動を保留した\n次の操作: ")
    assert _records(engine_env, "session") == []
    (path,) = (session_review.directory() / "runs").glob("*.json")
    record = run_skill_state.load(path.stem)
    assert record.launch_deferred and record.session_id is None and record.executor is None
    batch = session_review.read(path)
    assert batch["status"] == "running" and not batch.get("error") and not batch.get("processes")
    assert len(session_review.pending()) == 1

    retry_cli = ["--resume", path.stem] if retry == "explicit" else cli
    code, _out, error = _run(retry_cli, capsys)
    if contention == "before-analysis":
        lock.release()
        monkeypatch.setattr(run_skill_batch, "execution_live", original_live)
    assert code == 1 and "起動を保留" in error
    assert run_skill_state.load(path.stem).launch_deferred
    assert not session_review.read(path).get("error")
    assert _records(engine_env, "session") == []

    monkeypatch.setattr(run_skill_batch, "launch_access", enter)
    old_prompt = f'<atk-auto source="run-skill" kind="goal">\n目的\n</atk-auto>\nbatch manifest: {path}'
    with late_descendant.held_process(tmp_path, old_prompt) as owner:
        code, stdout, error = _run(retry_cli, capsys)
        assert code == 1 and stdout == ""
        if retry == "explicit":
            assert error.startswith("警告: 振り返りの子が実行中\n次の操作: ")
        else:
            assert error == ""
        assert owner.poll() is None
        assert _records(engine_env, "session") == []

    def register_under_admission(args, pid):
        with pytest.raises(filelock.Timeout), lock:
            pytest.fail("子の登録前に起動側が回収ロックを解放した")
        record_executor(args, pid)

    monkeypatch.setattr(run_skill_batch, "record_executor", register_under_admission)
    shell_argument = f"cat <<'TEXT'\nbatch manifest: {path}\nTEXT"
    with late_descendant.held_process(tmp_path, shell_argument) as unrelated:
        code, _out, error = _run(retry_cli, capsys)
        assert unrelated.poll() is None
    assert code == 0, error
    (session,) = _records(engine_env, "session")
    assert session["env"]["AGENT_TOOLKIT_RUN_SKILL_ID"] == path.stem
    assert "--resume" not in session["argv"]
    assert session_review.read(path)["status"] == "completed"
    assert run_skill_state.load(path.stem).status == "completed"
    assert not session_review.pending()


@pytest.mark.real_host
@pytest.mark.skipif(os.name == "nt", reason="親の強制終了後も同じ子が残るPOSIXの順序を検証する")
@pytest.mark.parametrize("stop_at", ["before-attach", "between-attachments", "after-attach"])
@pytest.mark.parametrize("previous_child", [False, True], ids=["fresh", "stale-batch-owner"])
def test_batch_parent_exit_preserves_live_child(
    engine_env: _Env, tmp_path, monkeypatch, capsys, stop_at, previous_child
) -> None:
    transcript = tmp_path / "pending.jsonl"
    transcript.write_text('{"type":"user","message":{"role":"user","content":"テスト"}}\n', encoding="utf-8")
    session_review.record(
        {
            "hook_event_name": "SessionStart",
            "session_id": "pending",
            "transcript_path": str(transcript),
            "cwd": str(engine_env.repo),
        },
        host="claude",
        target_repo="https://example.com/team/repo",
    )
    release = tmp_path / "orphan-release"
    ready = tmp_path / "orphan-pid"
    monkeypatch.setenv("BATCH_FIXTURE_RELEASE", str(release))
    monkeypatch.setenv("BATCH_FIXTURE_READY", str(ready))
    monkeypatch.setenv("BATCH_FIXTURE_STOP_AT", stop_at)
    monkeypatch.setenv("BATCH_FIXTURE_PREVIOUS_CHILD", str(int(previous_child)))
    cli = ["--timeout", "30", "--args", "batch", "agent-toolkit:review-session"]
    child_code = textwrap.dedent("""
        import os, pathlib, time
        ready = pathlib.Path(os.environ["BATCH_FIXTURE_READY"])
        partial = ready.with_suffix(".writing")
        partial.write_text(str(os.getpid()), encoding="ascii")
        partial.replace(ready)
        release = pathlib.Path(os.environ["BATCH_FIXTURE_RELEASE"])
        deadline = time.monotonic() + 25
        while not release.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
    """)
    parent_code = f"child_code = {child_code!r}\n" + textwrap.dedent("""
        import os, pathlib, subprocess, sys, time
        from agent_toolkit import atk
        from agent_toolkit._atk import run_skill_batch, run_skill_state
        from agent_toolkit._common import automated_prompt, process_tree, session_registry, session_review

        ready = pathlib.Path(os.environ["BATCH_FIXTURE_READY"])
        scope = process_tree.process_scope
        def launch(argv, **options):
            launch_env = options.get("env") or {}
            manifest = launch_env.get(session_review.BATCH_ENV)
            run_id = launch_env.get(run_skill_state.RUN_ID_ENV)
            if manifest is not None and automated_prompt.carries_batch_run(argv[-1], run_id):
                if os.environ["BATCH_FIXTURE_PREVIOUS_CHILD"] == "1":
                    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"]) as old:
                        identity = session_registry.ProcessIdentity.of(old.pid)
                        old.terminate()
                        old.wait()
                    session_review.BatchWriter(pathlib.Path(manifest)).attach(identity)
                argv = [sys.executable, "-c", child_code, argv[-1]]
                options.update(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return scope(argv, **options)

        def stop():
            deadline = time.monotonic() + 10
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            os._exit(41 if ready.exists() else 42)

        if os.environ["BATCH_FIXTURE_STOP_AT"] == "before-attach":
            run_skill_state.RecordWriter.attach = lambda *_args: stop()
        elif os.environ["BATCH_FIXTURE_STOP_AT"] == "between-attachments":
            run_skill_batch.record_executor = lambda *_args: stop()
        else:
            attach = run_skill_batch.record_executor
            def attach_then_stop(*args):
                attach(*args)
                stop()
            run_skill_batch.record_executor = attach_then_stop

        process_tree.process_scope = launch
        atk.main(sys.argv[1:])
    """)
    try:
        stopped = subprocess_diagnostics.run_with_timeout_diagnostics(
            [sys.executable, "-c", parent_code, "run-skill", *cli],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
            check=False,
        )
        assert stopped.returncode == 41, stopped.stderr
        owner = psutil.Process(int(ready.read_text(encoding="ascii")))
        (path,) = (session_review.directory() / "runs").glob("*.json")
        batch = session_review.read(path)
        assert bool(batch.get("processes")) == (previous_child or stop_at == "after-attach")
        executor = run_skill_state.load(path.stem).executor
        assert (executor.pid if executor else None) == (None if stop_at == "before-attach" else owner.pid)
        prepared = pathlib.Path(batch["prepared"][0]["work_dir"])
        assert _run(["--resume", path.stem], capsys)[0] == 1
        assert _run(cli, capsys)[0] == 1
        scheduled = argparse.Namespace(scheduled=True, timeout=30, skill="agent-toolkit:review-session", args="batch")
        assert run_skill_batch.dispatch(scheduled, lambda _: pytest.fail("実行中の対象を再起動した")) == 1
        assert session_review.read(path)["status"] == "running"
        assert owner.is_running() and owner.status() != psutil.STATUS_ZOMBIE
        assert _records(engine_env, "session") == []
        assert prepared.is_dir()
        assert prepared in sweep._review_preparations(prepared.parent)
        release.touch()
        assert not process_tree.wait_until_released([owner], timeout=10), "解放後も子が実行中です"
        assert _run(cli, capsys)[0] == 0
        assert len(_records(engine_env, "session")) == 1
    finally:
        release.touch(exist_ok=True)


def test_child_session_does_not_inherit_restart_spec(
    engine_env: _Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_RESTART_SPEC", str(engine_env.records / "restart-spec.json"))

    code, _out, err = _run(["--target-repo", str(engine_env.repo), "my-skill"], capsys)

    assert code == 0, err
    env = _records(engine_env, "session")[0]["env"]
    assert env["AGENT_TOOLKIT_DELEGATED_SESSION"] is None
    assert env["AGENT_TOOLKIT_RESTART_SPEC"] is None


def test_child_session_carries_launcher_pid(
    engine_env: _Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(session_activity.LAUNCHER_PID_ENV, "0")

    code, _out, err = _run(["--target-repo", str(engine_env.repo), "my-skill"], capsys)

    assert code == 0, err
    assert _records(engine_env, "session")[0]["env"][session_activity.LAUNCHER_PID_ENV] == str(os.getpid())


def test_descendant_holding_output_does_not_delay_result(
    engine_env: _Env, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(run_skill, "OUTPUT_DRAIN_SECONDS", 0.5)
    pid_file = tmp_path / "detached.pid"
    monkeypatch.setenv("FAKE_SESSION_DETACH_PID_FILE", str(pid_file))
    try:
        started = time.monotonic()
        code, out, err = _run(["--target-repo", str(engine_env.repo), "my-skill"], capsys)
        elapsed = time.monotonic() - started

        assert code == 0, err
        assert out.startswith("成功: ")
        assert pid_file.exists(), "出力を保持する子孫が起動しなかった"
        assert psutil.pid_exists(int(pid_file.read_text(encoding="utf-8"))), "子孫が先に終わり、待ちの上限を検証できない"
        assert elapsed < 60
        log = _log_files(engine_env)[0].read_text(encoding="utf-8")
        assert "[stdout] session stdout line" in log
        assert "出力の読み取りを打ち切った" in log
    finally:
        if pid_file.exists():
            with contextlib.suppress(psutil.Error):
                psutil.Process(int(pid_file.read_text(encoding="utf-8"))).kill()


def test_abnormal_session_exit_propagates_code_with_failure_line(
    engine_env: _Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("FAKE_SESSION_EXIT", "3")

    code, out, err = _run(["--target-repo", str(engine_env.repo), "my-skill"], capsys)

    assert code == 3
    assert not out
    assert err.startswith("失敗: ") and "\n次の操作: " in err
    assert str(_log_files(engine_env)[0]) in err
    assert "原因を確かめ、解消してから`atk run-skill`を元の引数で再実行する" in err
    assert "次回の定期実行" not in err


def test_same_skill_is_not_started_twice_but_other_skill_runs(
    engine_env: _Env, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    started = tmp_path / "started"
    release = tmp_path / "release"
    env = {**os.environ, "FAKE_SESSION_STARTED_FILE": str(started), "FAKE_SESSION_HOLD_FILE": str(release)}
    agent_toolkit_root = pathlib.Path(run_skill.__file__).resolve().parents[2]
    env["PYTHONPATH"] = os.pathsep.join((str(agent_toolkit_root), env.get("PYTHONPATH", "")))
    with process_tree.process_scope(
        [
            sys.executable,
            "-c",
            "import sys; from agent_toolkit import atk; atk.main(sys.argv[1:])",
            "run-skill",
            "--target-repo",
            str(engine_env.repo),
            "busy-skill",
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as first:
        try:
            deadline = time.monotonic() + 60
            while not started.exists():
                assert first.poll() is None, first.communicate()
                assert time.monotonic() < deadline, "1回目のセッションが開始しなかった"
                time.sleep(0.05)

            code, out, err = _run(["--target-repo", str(engine_env.repo), "busy-skill"], capsys)
            assert code == run_skill.CONCURRENT_EXIT_CODE
            assert not out
            assert err.startswith("失敗: ")
            assert "進行中の実行の終了を確認してから、`atk run-skill`を元の引数で再実行する" in err
            assert "次回の定期実行" not in err
            assert len(_records(engine_env, "session")) == 1

            release.write_text("release")
            other_code, _other_out, other_err = _run(["--target-repo", str(engine_env.repo), "other-skill"], capsys)
            assert other_code == 0, other_err
            assert len(_records(engine_env, "session")) == 2
        finally:
            release.write_text("release")
            first.communicate(timeout=60)
    assert first.returncode == 0


def _expire_when_published(monkeypatch: pytest.MonkeyPatch, path: pathlib.Path) -> None:
    monotonic, wait = time.monotonic, subprocess.Popen.wait
    offset = 0.0

    def wait_or_expire(process: subprocess.Popen[typing.Any], timeout: float | None = None) -> int:
        nonlocal offset
        # 期限を決めた後に呼ばれる待機で進める。合図だけで進めると、期限より先に進んで時間切れにならない。
        # pyfltr: allow-comment(判断の理由)
        if not offset and "--session-id" in typing.cast(list[str], process.args) and helpers.read_published(path):
            offset = 3600.0
            raise subprocess.TimeoutExpired(process.args, timeout or 0)
        return wait(process, timeout)

    monkeypatch.setattr(subprocess.Popen, "wait", wait_or_expire)
    monkeypatch.setattr(time, "monotonic", lambda: monotonic() + offset)


def test_timeout_terminates_session_and_descendants(
    engine_env: _Env, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pid_file = tmp_path / "grandchild.pid"
    monkeypatch.setenv("FAKE_SESSION_SPAWN_PID_FILE", str(pid_file))
    _expire_when_published(monkeypatch, pid_file)

    code, _out, err = _run(["--target-repo", str(engine_env.repo), "--timeout", "600", "my-skill"], capsys)

    assert code == run_skill.TIMEOUT_EXIT_CODE
    assert err.startswith("失敗: ")
    assert "ログで進行状況を確かめ、必要なら`--timeout`を延ばして" in err
    assert "`atk run-skill`を元の対象・スキル・スキル引数で再実行する" in err
    assert "次回の定期実行" not in err
    assert pid_file.exists(), "子孫プロセスが時間上限より前に起動しなかった"
    grandchild = int(pid_file.read_text(encoding="utf-8"))
    while psutil.pid_exists(grandchild) and psutil.Process(grandchild).status() not in (
        psutil.STATUS_ZOMBIE,
        psutil.STATUS_DEAD,
    ):
        time.sleep(0.05)
    assert "時間上限（600秒）を超えたため終了させた" in _log_files(engine_env)[0].read_text(encoding="utf-8")


def test_unreclaimed_timeout_is_failure_and_resume_reclaims_same_descendant(
    engine_env: _Env, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pid_file = tmp_path / "grandchild.pid"
    monkeypatch.setenv("FAKE_SESSION_SPAWN_PID_FILE", str(pid_file))
    _expire_when_published(monkeypatch, pid_file)
    real_stop = process_tree.stop_tree_by_pid

    def leave_grandchild(pid: int, **kwargs: typing.Any) -> process_tree.TreeStopResult | None:
        del kwargs
        root = psutil.Process(pid)
        grandchild = psutil.Process(int(pid_file.read_text(encoding="utf-8")))
        root.kill()
        return process_tree.TreeStopResult([root, grandchild], [grandchild], [])

    monkeypatch.setattr(process_tree, "stop_tree_by_pid", leave_grandchild)
    monkeypatch.setattr(run_skill, "OUTPUT_DRAIN_SECONDS", 0.2)
    code, _out, err = _run(["--target-repo", str(engine_env.repo), "--timeout", "600", "my-skill"], capsys)
    monkeypatch.setattr(process_tree, "stop_tree_by_pid", real_stop)
    grandchild = psutil.Process(int(pid_file.read_text(encoding="utf-8")))
    reclaim_dir = reclaim_records.path(0, 0.0).parent
    try:
        assert code == 1
        assert "子プロセスの停止を確認できない" in err and "--resume" in err
        assert grandchild.is_running()
        assert len(list(reclaim_dir.glob("*.json"))) == 1
        run_id = _records(engine_env, "session")[0]["env"]["AGENT_TOOLKIT_RUN_SKILL_ID"]

        _resumed_code, _resumed_out, resumed_err = _run(["--resume", run_id], capsys)

        while process_tree._holds_resources(grandchild):  # noqa: SLF001
            time.sleep(0.05)
        assert not list(reclaim_dir.glob("*.json"))
    finally:
        with contextlib.suppress(psutil.Error):
            grandchild.kill()


def test_logs_older_than_retention_are_removed(engine_env: _Env, capsys: pytest.CaptureFixture[str]) -> None:
    log_dir = engine_env.state / "agent-toolkit" / "run-skill"
    log_dir.mkdir(parents=True)
    now = time.time()
    old = log_dir / "old.log"
    recent = log_dir / "recent.log"
    for path, age_days in ((old, 31), (recent, 29)):
        path.write_text("過去の実行\n", encoding="utf-8")
        mtime = now - age_days * 24 * 60 * 60
        os.utime(path, (mtime, mtime))

    code, _out, err = _run(["--target-repo", str(engine_env.repo), "my-skill"], capsys)

    assert code == 0, err
    assert not old.exists()
    assert recent.exists()


@pytest.mark.parametrize("batch_reply", [None, "follow-instructions", "exit-zero", "reuse-saved"])
def test_public_runner_stops_limited_cli_and_switches_same_conversation(
    engine_env: _Env,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    batch_reply: str | None,
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "subscription-test")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_ENV", "ANTHROPIC_API_KEY=payg-test-key\n")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD", "unlimited")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_WEEKLY_BUDGET_USD", "unlimited")
    monkeypatch.setenv("FAKE_CONNECTION_LIMIT", "1")
    options = ["--target-repo", str(engine_env.repo), "--timeout", "60", "switch-skill"]
    remote = None
    if batch_reply:
        transcript = tmp_path / "pending.jsonl"
        transcript.write_text('{"type":"user","message":{"role":"user","content":"テスト"}}\n', encoding="utf-8")
        session_review.record(
            {
                "hook_event_name": "SessionStart",
                "session_id": "pending",
                "transcript_path": str(transcript),
                "cwd": str(engine_env.repo),
            },
            host="claude",
            target_repo="https://example.com/team/repo",
        )
        notes = tmp_path / "notes"
        branch = git_repository.git_output(notes, "branch", "--show-current")
        remote = git_repository.init_bare_repository(tmp_path / "reports.git", initial_branch=branch)
        git_repository.run_git(notes, "remote", "add", "origin", str(remote))
        git_repository.run_git(notes, "commit", "--allow-empty", "-m", "base")
        git_repository.run_git(notes, "push", "-u", "origin", "HEAD")
        monkeypatch.setenv("FAKE_BATCH_RESUME_REPLY", batch_reply)
        monkeypatch.setenv("FAKE_REPORT_REMOTE", "1")
        options = ["--timeout", "60", "--args", "batch", "agent-toolkit:review-session"]
        result = subprocess_diagnostics.run_with_timeout_diagnostics(
            [sys.executable, "-c", "import sys; from agent_toolkit import atk; atk.main(sys.argv[1:])", "run-skill", *options],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
            check=False,
        )
        code, error = result.returncode, result.stderr
    else:
        code, _out, error = _run(options, capsys)
    if batch_reply == "exit-zero":
        assert code == 1 and "finish: report-unsynced" in error
    else:
        assert code == 0, error
    sessions = _records(engine_env, "session")
    assert [record["connection"] for record in sessions] == ["subscription", "payg"]
    first, resumed = (record["argv"] for record in sessions)
    assert resumed[resumed.index("--resume") + 1] == first[first.index("--session-id") + 1]
    assert len({record["env"]["AGENT_TOOLKIT_RUN_SKILL_ID"] for record in sessions}) == 1
    assert process_state.stopped(sessions[0]["pid"])
    assert [record["connection"] for record in _records(engine_env, "probe")] == ["subscription", "subscription", "payg"]
    if batch_reply:
        run_id = sessions[1]["env"]["AGENT_TOOLKIT_RUN_SKILL_ID"]
        startup = json.loads(sessions[1]["env"]["AGENT_TOOLKIT_SESSION_START_INPUT"])
        manifest_path = pathlib.Path(startup["batch_manifest"])
        manifest = session_review.read(manifest_path)
        assert [item["session_id"] for item in manifest["prepared"]] == ["pending"]
        if batch_reply == "exit-zero":
            assert manifest["status"] == "failed" and session_review.pending()
        else:
            assert manifest["status"] == "completed" and manifest["analysis_succeeded"]
            assert not session_review.pending()
            assert remote is not None
            report = git_repository.run_git(remote, "show", f"HEAD:2026/10/{run_id}.md").stdout
            assert f"run_skill_run_id: {run_id}" in report and "pending" in report
            if batch_reply == "reuse-saved":
                before = json.loads((engine_env.records / "before-resume.snapshot").read_text(encoding="utf-8"))
                assert before["status"] == "running"
                assert session_review.batch_analysis_path(manifest_path).read_text(encoding="utf-8") == before["analysis"]
                assert git_repository.git_output(remote, "rev-parse", "HEAD") == before["report_commit"]
                assert git_repository.git_output(remote, "ls-tree", "--name-only", "HEAD:2026/10").splitlines() == sorted(
                    ["20261016-100000-001.md", f"{run_id}.md"]
                )
            assert _run(["--resume", run_id], capsys)[0] == 0
            assert len(_records(engine_env, "session")) == 2


@pytest.mark.parametrize(
    ("engine", "batch"),
    [
        ("claude", False),
        ("claude", True),
        pytest.param("codex", False, marks=pytest.mark.windows),
        ("codex", True),
    ],
)
def test_public_resume_restores_execution_after_launcher_process_exit(
    engine_env: _Env,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    engine: str,
    batch: bool,
) -> None:
    set_orchestrate_environment(monkeypatch, f"{engine}:test-model/high")
    environment = {
        **os.environ,
        "FAKE_SESSION_EXIT": "7",
        "FAKE_REPORT_MODE": "missing",
        "FAKE_RECORD_THREAD": "1",
    }
    if engine == "claude":
        environment.update(
            {
                "CLAUDE_CODE_OAUTH_TOKEN": "subscription-test",
                "AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_ENV": "ANTHROPIC_API_KEY=payg-test-key\n",
                "AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD": "unlimited",
            }
        )
    launcher = [sys.executable, "-c", "import sys; from agent_toolkit import atk; atk.main(sys.argv[1:])", "run-skill"]
    if os.name == "nt":
        bootstrap = textwrap.dedent("""
            import subprocess
            import sys
            from pathlib import Path
            from agent_toolkit import atk

            fake_codex = str(Path(sys.argv.pop(1)) / "codex")
            class FakeCodexProcess(subprocess.Popen):
                def __init__(self, command, *args, **kwargs):
                    if isinstance(command, (list, tuple)) and command and command[0] == "codex":
                        command = [sys.executable, fake_codex, *command[1:]]
                    super().__init__(command, *args, **kwargs)
            subprocess.Popen = FakeCodexProcess
            atk.main(sys.argv[1:])
            """)
        launcher = [sys.executable, "-c", bootstrap, str(engine_env.bin_dir), "run-skill"]
    options = ["--target-repo", str(engine_env.repo), "--timeout", "60", "--args", "元の追加指示", "resume-skill"]
    if batch:
        transcript = tmp_path / "resume-source.jsonl"
        transcript.write_text(
            json.dumps({"type": "user", "message": {"role": "user", "content": "元の要求"}}) + "\n", encoding="utf-8"
        )
        session_review.record(
            {
                "hook_event_name": "SessionStart",
                "session_id": "resume-source",
                "transcript_path": str(transcript),
                "cwd": str(engine_env.repo),
            },
            host="claude",
            target_repo="https://example.com/team/repo",
        )
        options = ["--timeout", "60", "--args", "batch auto 元の追加指示", "agent-toolkit:review-session"]
    first = subprocess.run(
        [*launcher, *options],
        env=environment,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    assert first.returncode == 7, (first.stderr, [p.read_text(encoding="utf-8") for p in _log_files(engine_env)])
    original = _records(engine_env, "session")[0]
    run_id = original["env"]["AGENT_TOOLKIT_RUN_SKILL_ID"]
    record_path = engine_env.state / "agent-toolkit/run-skill/runs" / f"{run_id}.json"
    before = json.loads(record_path.read_text(encoding="utf-8"))
    old_time = time.time() - 35 * 24 * 60 * 60
    for path in (record_path, pathlib.Path(before["log_path"])):
        os.utime(path, (old_time, old_time))
    environment.update(
        FAKE_SESSION_EXIT="0", FAKE_REPORT_MODE="saved", FAKE_PROBE_REJECT_COUNT="2" if engine == "claude" else "0"
    )
    environment["FAKE_CAPTURE_RUN_RECORD"] = str(record_path)
    with process_tree.process_scope(
        [*launcher, "--resume", run_id],
        env=environment,
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    ) as resumed:
        _out, error = resumed.communicate(timeout=120)
        assert resumed.returncode == 0, error
    sessions = _records(engine_env, "session")
    assert len(sessions) == 2
    active = sessions[1]["active_run"]
    assert active["status"] == "running" and active["remaining"] == before["remaining"]
    assert active["input"] == before["input"]
    assert json.loads(sessions[1]["env"]["AGENT_TOOLKIT_SESSION_START_INPUT"]) == json.loads(
        original["env"]["AGENT_TOOLKIT_SESSION_START_INPUT"]
    )
    assert sessions[1]["cwd"] == original["cwd"]
    if engine == "claude":
        argv = sessions[1]["argv"]
        assert argv[argv.index("--resume") + 1] == original["argv"][original["argv"].index("--session-id") + 1]
        assert sessions[1]["connection"] == "payg"
    else:
        assert sessions[1]["argv"][-2] == "01234567-89ab-cdef-0123-456789abcdef"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["status"] == "completed" and 0 < record["remaining"] < 60
    if batch:
        manifest = pathlib.Path(record["input"]["batch_manifest"])
        value = session_review.read(manifest)
        assert value["status"] == "completed"
        assert [prepared["session_id"] for prepared in value["prepared"]] == ["resume-source"]
        assert not session_review.pending()
