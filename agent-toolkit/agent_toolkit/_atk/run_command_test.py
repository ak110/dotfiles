from __future__ import annotations

import contextlib
import json
import os
import pathlib
import secrets
import shlex
import signal
import subprocess
import sys
import threading
import time

import psutil
import pytest

from agent_toolkit._atk import managed_temp, run_command
from agent_toolkit._atk.managed_temp import sweep
from agent_toolkit._common import delegated_session, process_tree
from agent_toolkit._testing import git_repository, late_descendant


def _holds_resources(process: psutil.Process) -> bool:
    try:
        return process.is_running() and process.status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD)
    except psutil.NoSuchProcess:
        return False


def test_argv_digest_distinguishes_argument_boundaries_and_order() -> None:
    argv = ["tool", "α", "a b", "c"]
    digest = run_command.argv_digest(argv)
    assert digest == run_command.argv_digest(list(argv))
    assert all(
        run_command.argv_digest(other) != digest
        for other in (["tool", "α", "a", "b c"], ["tool", "a b", "α", "c"], ["tool", "α", "a  b", "c"])
    )


def test_wrapper_record_and_progress_do_not_copy_child_arguments(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = secrets.token_hex()
    monkeypatch.setattr(run_command, "is_human_terminal", lambda: True)
    monkeypatch.setattr(run_command.managed_temp, "create_output_temp", lambda _prefix: tmp_path)
    metadata, code, failure = run_command.execute([sys.executable, "-c", "import sys; sys.exit(7)", marker], tmp_path, 10)
    output = capsys.readouterr()
    assert metadata["record_path"] is not None
    raw = pathlib.Path(metadata["record_path"]).read_text(encoding="utf-8")
    if any(marker in text for text in (raw, output.out, output.err)):
        pytest.fail("検証引数が診断に含まれる", pytrace=False)
    assert code == 7 and failure is None and "実行中" in output.err


@pytest.mark.parametrize(
    ("program", "args", "accepted"),
    [
        ("pyfltr", ["run", "--no-fix", "--output-format=jsonl", "--pytest-args=-n 2", "sample_test.py"], True),
        ("pyfltr", ["run", "--no-fix", "--output-format=jsonl", "--commands=ruff-check", "sample_test.py"], True),
        ("pyfltr", ["run", "--no-fix", "--output-format", "jsonl"], True),
        ("pyfltr", ["run", "--no-fix", "--output-format=jsonl", "--output-format=text"], False),
        ("pyfltr", ["run", "--output-format=jsonl"], False),
        ("pyfltr", ["run", "--no-fix", "--output-format=jsonl", "--pytest-args=-k selection"], False),
        ("pyfltr", ["run", "--no-fix", "--output-format=jsonl", "--pytest-args=--basetemp fixtures"], False),
        ("other", ["run", "--no-fix", "--output-format=jsonl"], False),
    ],
)
def test_individual_verification_evidence_uses_actual_launch_options(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, program: str, args: list[str], accepted: bool
) -> None:
    executable = tmp_path / program
    monkeypatch.setattr(run_command.shutil, "which", lambda *_args, **_kwargs: str(executable))
    evidence = run_command._pyfltr_run_evidence([program, *args], tmp_path, {})
    assert evidence == (
        {"schema": "pyfltr-run-v1", "executable": run_command.argv_digest([str(executable.resolve())])} if accepted else None
    )


@pytest.mark.parametrize(
    ("program", "args", "expected"),
    [
        ("pyfltr", ["run", "--no-fix", "--commands=ruff-check", "sample.py"], True),
        ("pyfltr", ["run", "--no-fix", "--commands=ruff-check", "."], True),
        ("pyfltr", ["ci"], False),
        ("other", ["run", "--no-fix", "--commands=ruff-check", "sample.py"], False),
    ],
)
def test_pyfltr_run_leaves_execution_slot_management_to_pyfltr(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, program: str, args: list[str], expected: bool
) -> None:
    monkeypatch.setattr(run_command.shutil, "which", lambda name, **_kwargs: str(tmp_path / name))
    assert run_command._pyfltr_manages_slot([program, *args], tmp_path, {}) is expected


def _fake_pyfltr(directory: pathlib.Path, code: int) -> pathlib.Path:
    directory.mkdir()
    if os.name == "nt":
        path = directory / "pyfltr.cmd"
        path.write_text(f"@exit /b {code}\r\n", encoding="ascii")
    else:
        path = directory / "pyfltr"
        path.write_text(f"#!/bin/sh\nexit {code}\n", encoding="ascii")
        path.chmod(0o755)
    return path


@pytest.mark.parametrize(
    ("subcommand", "expects_outer_slot"),
    [
        (["run", "--no-fix", "--commands=ruff-check", "sample.py"], False),
        (["ci"], True),
    ],
)
def test_run_command_skips_outer_slot_only_when_pyfltr_run_manages_it(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    subcommand: list[str],
    expects_outer_slot: bool,
) -> None:
    (tmp_path / "sample.py").touch()
    pyfltr = _fake_pyfltr(tmp_path / "bin", 3)
    held = []
    monkeypatch.setattr(run_command.managed_temp, "create_output_temp", lambda _prefix: tmp_path / "output")
    (tmp_path / "output").mkdir()
    monkeypatch.setattr(run_command.execution_slot, "hold", lambda **kwargs: held.append(kwargs) or contextlib.nullcontext())
    _metadata, code, failure = run_command.execute([str(pyfltr), *subcommand], tmp_path, 30, verification=True)
    assert code == 3 and failure is None
    assert bool(held) is expects_outer_slot


@pytest.mark.parametrize(
    ("inherited", "extra", "expected"),
    [(None, None, False), ("1", None, True), (None, "1", True)],
)
def test_verification_requests_priority_only_with_ci_fix_mark(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    inherited: str | None,
    extra: str | None,
    expected: bool,
) -> None:
    if inherited is None:
        monkeypatch.delenv(delegated_session.SLOT_PRIORITY_ENV, raising=False)
    else:
        monkeypatch.setenv(delegated_session.SLOT_PRIORITY_ENV, inherited)
    pyfltr = _fake_pyfltr(tmp_path / "bin", 0)
    held = []
    outputs = iter((tmp_path / "output-1", tmp_path / "output-2"))
    for directory in (tmp_path / "output-1", tmp_path / "output-2"):
        directory.mkdir()
    monkeypatch.setattr(run_command.managed_temp, "create_output_temp", lambda _prefix: next(outputs))
    monkeypatch.setattr(run_command.execution_slot, "hold", lambda **kwargs: held.append(kwargs) or contextlib.nullcontext())
    environment = {delegated_session.SLOT_PRIORITY_ENV: extra} if extra is not None else None
    run_command.execute([str(pyfltr), "ci"], tmp_path, 30, verification=True, extra_env=environment)
    assert [kwargs["priority"] for kwargs in held] == [expected]

    seen_args = tmp_path / "seen-args.json"
    recorder = tmp_path / "bin-run" / "pyfltr"
    recorder.parent.mkdir(parents=True, exist_ok=True)
    recorder.write_text(
        f"#!{sys.executable}\nimport json, pathlib, sys\n"
        f"pathlib.Path({str(seen_args)!r}).write_text(json.dumps(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    recorder.chmod(0o755)
    run_command.execute([str(recorder), "run", "--no-fix"], tmp_path, 30, verification=True, extra_env=environment)
    passed = json.loads(seen_args.read_text(encoding="utf-8"))
    assert ("--slot-priority" in passed) is expected


@pytest.mark.skipif(os.name != "posix", reason="ホストからのプロセスグループSIGINTを再現する")
def test_execute_host_interrupt_reclaims_detached_descendant(tmp_path: pathlib.Path) -> None:
    parent_pid, child_pid = tmp_path / "parent.pid", tmp_path / "child.pid"
    verifier = tmp_path / "verifier.py"
    verifier.write_text(
        "import os,pathlib,subprocess,sys,time\n"
        f"parent=pathlib.Path({str(parent_pid)!r}); pending=parent.with_suffix('.pending')\n"
        "pending.write_text(str(os.getpid())); pending.replace(parent)\n"
        "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'],start_new_session=True)\n"
        f"marker=pathlib.Path({str(child_pid)!r}); pending=marker.with_suffix('.pending')\n"
        "pending.write_text(str(child.pid)); pending.replace(marker)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    driver = tmp_path / "driver.py"
    driver.write_text(
        "import contextlib,pathlib,signal,sys,time,psutil\n"
        "from agent_toolkit._atk import run_command\n"
        "def interrupted(number,frame):\n"
        " deadline=time.monotonic()+0.5\n"
        " with contextlib.suppress(psutil.NoSuchProcess):\n"
        f"  parent=psutil.Process(int(pathlib.Path({str(parent_pid)!r}).read_text()))\n"
        "  while parent.is_running() and parent.status()!=psutil.STATUS_ZOMBIE and time.monotonic()<deadline: "
        "time.sleep(0.01)\n"
        " raise KeyboardInterrupt\n"
        "signal.signal(signal.SIGINT,interrupted)\n"
        f"run_command.execute([sys.executable,{str(verifier)!r}],pathlib.Path({str(tmp_path)!r}),30)\n",
        encoding="utf-8",
    )
    environment = {
        **os.environ,
        "PYFLTR_CACHE_DIR": str(tmp_path / "pyfltr"),
        "PYTHONPATH": str(pathlib.Path(run_command.__file__).resolve().parents[2]),
    }
    known: list[psutil.Process] = []
    with (
        (tmp_path / "driver.stdout").open("wb") as out,
        (tmp_path / "driver.stderr").open("wb") as err,
        process_tree.process_scope(
            [sys.executable, str(driver)], env=environment, stdout=out, stderr=err, start_new_session=True
        ) as owned,
    ):
        try:
            deadline = time.monotonic() + 15
            while not child_pid.exists() and owned.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert child_pid.exists()
            child = psutil.Process(int(child_pid.read_text(encoding="utf-8")))
            known = process_tree.collect_descendants(owned.pid)
            os.killpg(owned.pid, signal.SIGINT)
            assert owned.wait(timeout=15) != 0
            assert not _holds_resources(child)
            assert not any(_holds_resources(process) for process in known)
        finally:
            process_tree.stop_tree(None, known=known)


@pytest.fixture(autouse=True)
def _agent_output(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_command, "is_human_terminal", lambda: False)


@pytest.mark.parametrize("changed", [None, "worktree", "head"])
def test_reuse_requires_unchanged_execution_state(monkeypatch, tmp_path, changed):
    repo = git_repository.init_repository(tmp_path / "repo", files={"value.txt": "original"}, commit_message="初期状態")
    original = git_repository.git_output(repo, "rev-parse", "HEAD")
    output = tmp_path / "output"
    output.mkdir()
    monkeypatch.setattr(run_command.managed_temp, "create_output_temp", lambda _prefix: output)
    if changed == "worktree":
        argv = [sys.executable, "-c", "import pathlib; pathlib.Path('value.txt').write_text('changed', encoding='utf-8')"]
    elif changed == "head":
        argv = ["git", "commit", "--quiet", "--allow-empty", "-m", "実行中のバージョン変更"]
    else:
        argv = [sys.executable, "-c", "pass"]
    observed, code, failure = run_command.execute(argv, repo, 30)
    assert code == 0 and failure is None
    git_repository.run_git(repo, "reset", "--hard", original)
    assert observed["record_path"] is not None
    reused = run_command.reusable_success(pathlib.Path(observed["record_path"]), argv, repo)
    assert (reused is not None) == (changed is None)


def test_reuse_uses_supplied_evidence_head_without_accepting_dirty_worktree(tmp_path: pathlib.Path) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", files={"value.txt": "original"}, commit_message="初期状態")
    original = git_repository.git_output(repo, "rev-parse", "HEAD")
    argv = [sys.executable, "-c", "pass"]
    observed, code, failure = run_command.execute(argv, repo, 30)
    assert code == 0 and failure is None
    assert observed["record_path"] is not None
    record = pathlib.Path(observed["record_path"])
    git_repository.run_git(repo, "commit", "--quiet", "--allow-empty", "-m", "記録後のバージョン変更")
    assert run_command.reusable_success(record, argv, repo) is None
    assert run_command.reusable_success(record, argv, repo, equivalent_head=original) is not None
    (repo / "value.txt").write_text("dirty", encoding="utf-8")
    assert run_command.reusable_success(record, argv, repo, equivalent_head=original) is None


@pytest.mark.parametrize("environment", [".venv", "node_modules"])
def test_reuse_requires_the_local_tool_runtime(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, environment: str
) -> None:
    repo = git_repository.init_repository(
        tmp_path / "repo", files={".gitignore": f"{environment}/\n"}, commit_message="初期状態"
    )
    child = repo / environment / "tools" / "validate.py"
    child.parent.mkdir(parents=True)
    child.write_text("raise SystemExit(0)", encoding="utf-8")
    clock = time.time_ns
    monkeypatch.setattr(run_command.time, "time_ns", lambda: clock() + 2_000_000_000)
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    outputs = iter((first, second))
    monkeypatch.setattr(run_command.managed_temp, "create_output_temp", lambda _prefix: next(outputs))
    argv = [sys.executable, str(child)]
    observed, code, failure = run_command.execute(argv, repo, 30)
    assert code == 0 and failure is None
    assert observed["verification_inputs"] is not None
    assert observed["record_path"] is not None
    saved = pathlib.Path(observed["record_path"])
    assert run_command.reusable_success(saved, argv, repo) is not None

    replacement = child.with_suffix(".new")
    replacement.write_text("raise SystemExit(1)", encoding="utf-8")
    replacement.replace(child)
    assert run_command.reusable_success(saved, argv, repo) is None
    assert run_command.execute(argv, repo, 30)[1] == 1


@pytest.mark.usefixtures("leaf_git_commands")
def test_reuse_rejects_dirty_submodule_and_legacy_clean_record(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = git_repository.init_repository(tmp_path / "module", files={"tracked": "基準\n"}, commit_message="基準")
    repo = git_repository.init_repository(tmp_path / "repo", commit_message="初期状態")
    git_repository.run_git(repo, "-c", "protocol.file.allow=always", "submodule", "add", str(source), "sub")
    git_repository.commit_all(repo, "サブモジュールを登録")
    git_repository.run_git(repo, "config", "diff.ignoreSubmodules", "all")
    child_file = repo / "sub" / "tracked"
    argv = [sys.executable, "-c", "print('verification completed')"]
    output_paths = (tmp_path / "dirty-record", tmp_path / "clean-record")
    for output in output_paths:
        output.mkdir()
    outputs = iter(output_paths)
    monkeypatch.setattr(run_command.managed_temp, "create_output_temp", lambda _prefix: next(outputs))

    child_file.write_text("未保存\n", encoding="utf-8")
    observed, code, failure = run_command.execute(argv, repo, 30)
    assert code == 0 and failure is None
    child_file.write_text("基準\n", encoding="utf-8")
    assert observed["record_path"] is not None
    assert run_command.reusable_success(pathlib.Path(observed["record_path"]), argv, repo) is None
    assert observed["git_status"] and observed["execution_conditions"] is None

    clean, code, failure = run_command.execute(argv, repo, 30)
    assert code == 0 and failure is None
    assert clean["record_path"] is not None
    record_path = pathlib.Path(clean["record_path"])
    assert run_command.reusable_success(record_path, argv, repo) is not None
    child_file.write_text("再利用前の未保存\n", encoding="utf-8")
    assert run_command.reusable_success(record_path, argv, repo) is None
    assert child_file.read_text(encoding="utf-8") == "再利用前の未保存\n"
    child_file.write_text("基準\n", encoding="utf-8")

    previous = json.loads(record_path.read_text(encoding="utf-8"))
    previous["execution_conditions"]["version"] = 6
    legacy_path = tmp_path / "legacy-success.json"
    legacy_path.write_text(json.dumps(previous), encoding="utf-8")
    assert run_command.reusable_success(legacy_path, argv, repo) is None


@pytest.mark.parametrize("agent", [False, True], ids=["human", "agent"])
def test_execute_reports_running_state_to_human_terminal(monkeypatch, tmp_path, capsys, agent):
    exit_code = 7
    release = tmp_path / "release"
    observed = []

    class GatedPopen(subprocess.Popen):
        def wait(self, timeout=None):
            if not release.exists():
                assert self.poll() is None
                observed.append(capsys.readouterr())
                release.touch()
            return super().wait(timeout=timeout)

    script = (
        "import pathlib,sys,time; release=pathlib.Path(sys.argv[1]); "
        "exec('while not release.exists(): time.sleep(0.01)'); "
        "print('child-out'); print('child-err', file=sys.stderr); sys.exit(int(sys.argv[2]))"
    )
    monkeypatch.setattr(run_command, "is_human_terminal", lambda: not agent)
    monkeypatch.setattr(run_command.managed_temp, "create_output_temp", lambda _prefix: tmp_path)
    monkeypatch.setattr(run_command.subprocess, "Popen", GatedPopen)
    monkeypatch.setattr(run_command, "_git_state", lambda _cwd: (None, None))
    metadata, code, failure = run_command.execute([sys.executable, "-c", script, str(release), str(exit_code)], tmp_path, 30)
    assert code == exit_code and failure is None
    assert observed and not observed[0].out
    if agent:
        assert not observed[0].err
    else:
        assert "実行中" in observed[0].err and str(tmp_path) in observed[0].err and str(release) not in observed[0].err
    assert metadata["stdout_path"] is not None
    assert pathlib.Path(metadata["stdout_path"]).read_bytes() == b"child-out\n"
    assert metadata["stderr_path"] is not None
    assert pathlib.Path(metadata["stderr_path"]).read_bytes() == b"child-err\n"
    assert metadata["record_path"] is not None
    assert json.loads(pathlib.Path(metadata["record_path"]).read_text(encoding="utf-8")) == metadata


def test_execute_timeout_stops_grandchildren_before_recording(monkeypatch, tmp_path):
    ready = tmp_path / "ready"
    release = tmp_path / "release"
    started: list[psutil.Process] = []

    class ReadyPopen(subprocess.Popen):
        def wait(self, timeout=None):
            if not started and timeout is not None:
                deadline = time.monotonic() + 30
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert ready.exists(), "孫の準備が時間内に完了しなかった"
                started.extend([psutil.Process(self.pid), *process_tree.collect_descendants(self.pid)])
            return super().wait(timeout=timeout)

    child = (
        f"import pathlib,time; release=pathlib.Path({str(release)!r}); pathlib.Path({str(ready)!r}).touch(); "
        "deadline=time.monotonic()+30; "
        "exec('while not release.exists():\\n assert time.monotonic()<deadline\\n time.sleep(0.01)'); "
        "print('late', flush=True)"
    )
    parent = f"import subprocess,sys; subprocess.Popen([sys.executable,'-c',{child!r}]).wait(timeout=30)"
    argv = (
        [sys.executable, "-c", parent]
        if os.name == "nt"
        else ["sh", "-c", shlex.join([sys.executable, "-c", child]) + " & wait"]
    )
    monkeypatch.setattr(run_command.managed_temp, "create_output_temp", lambda _prefix: tmp_path)
    monkeypatch.setattr(run_command, "_git_state", lambda _cwd: (None, None))
    monkeypatch.setattr(subprocess, "Popen", ReadyPopen)
    try:
        metadata, code, failure = run_command.execute(argv, tmp_path, 0.05)
        assert code == 124 and failure is None
        assert started
        assert not [p for p in started if _holds_resources(p)]
        assert metadata["stdout_path"] is not None
        output = pathlib.Path(metadata["stdout_path"])
        before = output.read_bytes()
        release.touch()
        assert output.read_bytes() == before
        assert metadata["stdout_bytes"] == len(before)
    finally:
        process_tree.reclaim_descendants(started, timeout=0.1)


def test_execute_reports_residual_descendants_in_failure(monkeypatch, tmp_path):
    release = tmp_path / "residual.release"
    argv = [sys.executable, "-c", late_descendant.held_source(release)]
    wait = subprocess.Popen.wait

    def ready_wait(self, timeout=None):
        if self.args == argv and timeout is not None:
            deadline = time.monotonic() + 30
            while not release.with_suffix(".ready").exists():
                assert self.poll() is None and time.monotonic() < deadline
                time.sleep(0.01)
        return wait(self, timeout=timeout)

    monkeypatch.setattr(subprocess.Popen, "wait", ready_wait)
    real_stop = process_tree.stop_process_tree

    def stop_with_residual(process):
        real_stop(process)
        return ["12345: residual-command"]

    monkeypatch.setattr(process_tree, "stop_process_tree", stop_with_residual)
    monkeypatch.setattr(run_command.managed_temp, "create_output_temp", lambda _prefix: tmp_path)
    metadata, code, failure = run_command.execute(argv, tmp_path, 0.05)
    assert code == 124 and failure is not None and "12345: residual-command" in failure
    assert metadata["failure"] == failure


def _saved(path: str | None) -> bytes:
    assert path is not None
    return pathlib.Path(path).read_bytes()


def test_execute_strips_inherited_venv(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    venv = tmp_path / "inherited"
    path = os.pathsep.join([str(tmp_path / "before"), str(venv / "bin"), "", str(venv / "Scripts"), os.defpath])
    monkeypatch.setenv("VIRTUAL_ENV", str(venv))
    monkeypatch.setenv("PATH", path)
    monkeypatch.setenv("PRESERVE_VALUE", "保持する")
    metadata, code, failure = run_command.execute(
        [sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"], tmp_path, 60
    )
    assert code == 0 and failure is None
    child = json.loads(_saved(metadata["stdout_path"]))
    assert "VIRTUAL_ENV" not in child
    assert child["PATH"] == os.pathsep.join([str(tmp_path / "before"), "", os.defpath])
    assert child["PRESERVE_VALUE"] == "保持する"
    assert os.environ["VIRTUAL_ENV"] == str(venv)


@pytest.mark.parametrize("verification", [False, True])
def test_execute_drops_a_distribution_pythonpath_outside_the_worktree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, verification: bool
) -> None:
    distribution = tmp_path / "plugin-input" / "agent-toolkit"
    worktree = tmp_path / "worktree"
    inside = worktree / "agent-toolkit"
    for root in (distribution, inside):
        (root / "agent_toolkit").mkdir(parents=True)
        (root / "agent_toolkit" / "__init__.py").write_text("", encoding="utf-8")
    other = tmp_path / "other"
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(distribution), str(other), str(inside)]))
    metadata, code, failure = run_command.execute(
        [sys.executable, "-c", "import os; print(os.environ.get('PYTHONPATH', ''))"],
        worktree,
        60,
        verification=verification,
    )
    assert code == 0 and failure is None
    assert _saved(metadata["stdout_path"]).decode().strip() == os.pathsep.join([str(other), str(inside)])


@pytest.mark.parametrize("verification", [False, True])
def test_verification_owns_shared_slot_and_child_inherits(tmp_path: pathlib.Path, verification: bool) -> None:
    probe = (
        "import json,os; from pyfltr.command import execution_slot; "
        "owner=execution_slot.read_owner(); "
        "print(json.dumps({'owner': owner.pid if owner else None, 'parent': os.getppid()})); "
        "exec('with execution_slot.hold(label=\"nested\"):\\n assert execution_slot.read_owner() is not None')"
    )
    driver = (
        "import json, pathlib, sys; from agent_toolkit._atk import run_command; "
        "metadata, code, failure = run_command.execute([sys.executable, '-c', sys.argv[1]], pathlib.Path(sys.argv[2]), 60, "
        "verification=sys.argv[3] == 'True'); "
        "print(json.dumps({'code': code, 'failure': failure, 'stdout': pathlib.Path(metadata['stdout_path']).read_text()}))"
    )
    environment = {
        **os.environ,
        "PYFLTR_CACHE_DIR": str(tmp_path / "pyfltr"),
        "PYTHONPATH": str(pathlib.Path(run_command.__file__).resolve().parents[2]),
    }
    completed = subprocess.run(
        [sys.executable, "-c", driver, probe, str(tmp_path), str(verification)],
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout.splitlines()[-1])
    assert result["code"] == 0, result
    observed = json.loads(result["stdout"])
    assert observed["owner"] == (observed["parent"] if verification else None)


@pytest.mark.parametrize("exit_code", [0, 7])
def test_execute_records_exit_modes_and_streams(tmp_path: pathlib.Path, exit_code: int) -> None:
    argv = [sys.executable, "-c", f"import sys; print('out'); print('err', file=sys.stderr); sys.exit({exit_code})"]
    metadata, code, failure = run_command.execute(argv, tmp_path, 60)
    assert code == exit_code and failure is None
    assert "argv" not in metadata and metadata["argv_digest"] == run_command.argv_digest(argv)
    assert metadata["cwd"] == str(tmp_path)
    assert metadata["child_exit_code"] == metadata["wrapper_exit_code"] == exit_code
    assert _saved(metadata["stdout_path"]) == b"out\n"
    assert _saved(metadata["stderr_path"]) == b"err\n"
    assert metadata["record_path"] is not None
    assert json.loads(pathlib.Path(metadata["record_path"]).read_text(encoding="utf-8")) == metadata


@pytest.mark.skipif(os.name != "posix", reason="POSIXシグナル終了の契約")
def test_signal_exit_returns_128_plus_signal(tmp_path: pathlib.Path) -> None:
    metadata, code, _failure = run_command.execute(
        [sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"], tmp_path, 60
    )
    assert code == metadata["wrapper_exit_code"] == 128 + signal.SIGTERM
    assert metadata["child_exit_code"] == -signal.SIGTERM
    assert metadata["signal"] == signal.SIGTERM


def test_start_failure_returns_125_with_empty_saved_streams(tmp_path: pathlib.Path) -> None:
    metadata, code, failure = run_command.execute([str(tmp_path / "missing-command")], tmp_path, 60)
    assert code == metadata["wrapper_exit_code"] == 125 and failure
    assert metadata["child_exit_code"] is None
    assert _saved(metadata["stdout_path"]) == b""
    assert _saved(metadata["stderr_path"]) == b""


def test_execute_records_owner_process_in_saved_area(tmp_path: pathlib.Path) -> None:
    metadata, _code, _failure = run_command.execute([sys.executable, "-c", "pass"], tmp_path, 60)
    assert metadata["stdout_path"] is not None
    area = pathlib.Path(metadata["stdout_path"]).parent
    assert sweep.owner_alive((area / managed_temp.OWNER_FILE).read_text(encoding="ascii"))


def test_success_in_the_short_pytest_slot_is_reusable(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", files={"value.txt": "original"}, commit_message="初期状態")
    monkeypatch.setattr(run_command.short_pytest, "arguments_are_short", lambda *_args: True)
    monkeypatch.setattr(run_command.short_pytest, "pytest_arguments", lambda _argv: ["sample_test.py"])
    monkeypatch.setattr(run_command.short_pytest, "uses_short_slot", lambda short: short)
    monkeypatch.setattr(run_command.short_pytest, "hold", lambda **_kwargs: contextlib.nullcontext())
    marker = run_command.short_pytest.LAUNCH_ENV
    argv = [sys.executable, "-c", f"import os; assert os.environ[{marker!r}] == '1'"]
    observed, code, failure = run_command.execute(argv, repo, 30, verification=True)
    assert code == 0 and failure is None
    assert observed["record_path"] is not None
    assert run_command.reusable_success(pathlib.Path(observed["record_path"]), argv, repo) is not None


@pytest.mark.skipif(os.name != "posix", reason="実行枠の複数プロセス保持とPOSIXのpyfltr実行を使う")
@pytest.mark.timeout(60)
def test_pyfltr_run_preserves_slot_wait_timeout_priority_and_processing_budget(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_dir = tmp_path / "pyfltr-cache"
    monkeypatch.setenv("PYFLTR_CACHE_DIR", str(cache_dir))
    monkeypatch.setenv("PYFLTR_EXECUTION_SLOTS", "2")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "sample.py").write_text("value = 1\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        "[tool.pyfltr]\n"
        "[tool.pyfltr.custom-commands.heavy]\n"
        'type = "linter"\nfast = true\nshort-static = false\ntargets = ["sample.py"]\n'
        f"path = {json.dumps(sys.executable)}\n"
        f"args = {json.dumps(['-c', 'print("ok")'])}\n"
        "[tool.pyfltr.custom-commands.quick]\n"
        'type = "linter"\nfast = true\nshort-static = true\ntargets = ["sample.py"]\n'
        f"path = {json.dumps(sys.executable)}\n"
        f"args = {json.dumps(['-c', 'print("quick")'])}\n"
        "[tool.pyfltr.custom-commands.slow-quick]\n"
        'type = "linter"\nfast = true\nshort-static = true\ntargets = ["sample.py"]\n'
        f"path = {json.dumps(sys.executable)}\n"
        f"args = {json.dumps(['-c', 'import time; time.sleep(2.5); print("slow-quick")'])}\n",
        encoding="utf-8",
    )
    pyfltr_bin = str(pathlib.Path(sys.executable).parent / "pyfltr")
    holder_code = (
        "import pathlib, sys, time\n"
        "from pyfltr.command import execution_slot\n"
        "ready = pathlib.Path(sys.argv[1])\n"
        "stop = pathlib.Path(sys.argv[2])\n"
        "with execution_slot.hold(label='holder'):\n"
        "    ready.touch()\n"
        "    while not stop.exists():\n"
        "        time.sleep(0.05)\n"
    )
    bystander_code = "from pyfltr.command import execution_slot\nwith execution_slot.hold(label='bystander'):\n    pass\n"
    stop_file = tmp_path / "stop"
    holders: list[subprocess.Popen[bytes]] = []
    bystander: subprocess.Popen[bytes] | None = None
    env = {**os.environ, "PYFLTR_CACHE_DIR": str(cache_dir)}
    try:
        for index in range(run_command.execution_slot.slot_count()):
            ready = tmp_path / f"ready-{index}"
            holders.append(subprocess.Popen([sys.executable, "-c", holder_code, str(ready), str(stop_file)], env=env))
            while not ready.exists():
                time.sleep(0.05)

        bystander = subprocess.Popen([sys.executable, "-c", bystander_code], env=env)
        lock_dir = cache_dir / "locks"
        while not (lock_dir.is_dir() and list(lock_dir.glob("execution.wait-*"))):
            time.sleep(0.05)

        for extra_env in (None, {delegated_session.SLOT_PRIORITY_ENV: "1"}):
            quick_obs, quick_code, quick_fail = run_command.execute(
                [pyfltr_bin, "run", "--no-fix", "--no-always-targets", "--commands=quick", "sample.py"],
                repo,
                10,
                verification=True,
                extra_env=extra_env,
                slot_wait_timeout=2,
            )
            assert quick_code == 0 and quick_fail is None and not quick_obs["slot_wait_timed_out"]

        slow_ok_obs, slow_ok_code, slow_ok_fail = run_command.execute(
            [pyfltr_bin, "run", "--no-fix", "--no-always-targets", "--commands=slow-quick", "sample.py"],
            repo,
            10,
            verification=True,
            slot_wait_timeout=1.0,
        )
        assert slow_ok_code == 0 and slow_ok_fail is None and not slow_ok_obs["slot_wait_timed_out"]

        slow_to_obs, slow_to_code, _ = run_command.execute(
            [pyfltr_bin, "run", "--no-fix", "--no-always-targets", "--commands=slow-quick", "sample.py"],
            repo,
            1.0,
            verification=True,
        )
        assert slow_to_code == 124 and slow_to_obs["timed_out"] is True

        seen_priority_wait = False
        stop_watch = threading.Event()

        def watch_waiters() -> None:
            nonlocal seen_priority_wait
            while not stop_watch.is_set() and not seen_priority_wait:
                if lock_dir.is_dir() and any("-m-priority-" in p.name for p in lock_dir.glob("execution.wait-*")):
                    seen_priority_wait = True
                    return
                time.sleep(0.05)

        watcher = threading.Thread(target=watch_waiters, daemon=True)
        watcher.start()
        heavy_obs, heavy_code, _ = run_command.execute(
            [pyfltr_bin, "run", "--no-fix", "--no-always-targets", "--commands=slow-quick,heavy", "sample.py"],
            repo,
            10,
            verification=True,
            extra_env={delegated_session.SLOT_PRIORITY_ENV: "1"},
            slot_wait_timeout=1.5,
        )
        stop_watch.set()
        watcher.join()
        assert heavy_code == 75
        assert heavy_obs["slot_wait_timed_out"] is True
        timing = json.loads(pathlib.Path(str(heavy_obs["timing_path"])).read_text(encoding="utf-8"))
        assert timing["slot_waits"][-1]["elapsed"] >= 1.5
        assert seen_priority_wait is True

        bystander.terminate()
        bystander.wait()
        bystander = None

        # 起動の遅さで落ちないよう、上限を実際の処理より十分長くし、待つ間だけ時計を上限より先へ進める。 pyfltr: allow-comment(判断の理由)
        budget = 600.0
        monotonic = time.monotonic
        family_waiting = run_command._family_waiting_for_slot
        skipped = 0.0

        def skip_budget(_holder: object) -> None:
            nonlocal skipped
            skipped = budget * 2

        def release_after_skip(pid: int) -> bool:
            waiting = family_waiting(pid)
            if waiting and skipped:
                stop_file.touch()
            return waiting

        monkeypatch.setattr(run_command, "_notify_slot_wait", skip_budget)
        monkeypatch.setattr(run_command, "_family_waiting_for_slot", release_after_skip)
        monkeypatch.setattr(time, "monotonic", lambda: monotonic() + skipped)
        resumed_obs, resumed_code, resumed_fail = run_command.execute(
            [pyfltr_bin, "run", "--no-fix", "--no-always-targets", "--commands=heavy", "sample.py"],
            repo,
            budget,
            verification=True,
        )
        assert skipped > budget
        assert resumed_code == 0 and resumed_fail is None and not resumed_obs["timed_out"]
    finally:
        stop_file.touch()
        if bystander is not None:
            bystander.terminate()
            bystander.wait()
        for proc in holders:
            proc.wait()
