import datetime
import json
import logging
import os
import shutil
import subprocess
import sys
import time
import types
import typing
from pathlib import Path

import filelock
import psutil
import pytest
from agent_toolkit._common import process_tree, windows_job
from agent_toolkit._testing import helpers

from pytools import post_apply
from pytools._internal import (
    common,
    post_apply_outcome,
    prune_installation,
    setup_mise,
    update_log,
)
from pytools._internal.prune_installation_test_helpers import UV_CACHE_MAINTENANCE, maintain, prepare, state_path

_REAL_RESOLVE_EXECUTABLE = common.resolve_executable
_REAL_RUN_SUBPROCESS = common.run_subprocess
_REAL_START_UV_CACHE_MAINTENANCE = prune_installation.start_cache_maintenance
_UV_CACHE_MAINTENANCE = ["uv-cache-maintenance"]
_HOLDER_SCRIPT = "import sys; print('ready', flush=True); sys.stdin.read()"


def test_uv_cache_is_pruned_every_time_and_never_wiped(tmp_path, monkeypatch):
    _, calls = prepare(tmp_path, monkeypatch, "full")
    completed = (prune_installation.MaintenanceResult.COMPLETED, "")
    assert prune_installation.clean_uv_cache() == completed
    assert prune_installation.clean_uv_cache() == completed
    assert calls.count(["/fixture/uv", "cache", "prune"]) == 2
    assert not any(command[1:] == ["cache", "clean"] for command in calls)
    assert not any("--force" in command for command in calls if "uv" in command[0])


@pytest.mark.parametrize("locked", [False, True])
def test_uv_cleanup_failure_is_retried_on_the_next_update(tmp_path, monkeypatch, locked):
    _, calls = prepare(tmp_path, monkeypatch, "full")
    normal = common.run_subprocess
    failing = True

    def execute(command, **kwargs):
        if command[1:] == ["cache", "prune"] and failing:
            calls.append(command)
            return subprocess.CompletedProcess(command, 2, "", "when waiting for lock on cache" if locked else "failed")
        return normal(command, **kwargs)

    monkeypatch.setattr(common, "run_subprocess", execute)
    results = prune_installation.MaintenanceResult
    result, _detail = prune_installation.clean_uv_cache()
    assert result is (results.DEFERRED if locked else results.FAILED)
    failing = False
    assert prune_installation.clean_uv_cache()[0] is results.COMPLETED
    assert calls.count(["/fixture/uv", "cache", "prune"]) == 2


@pytest.mark.windows
def test_update_does_not_wait_for_uv_cache_in_use(tmp_path, monkeypatch, host_environ, request):
    native_path = os.pathsep.join(part for part in host_environ()["PATH"].split(os.pathsep) if Path(part).name != "shims")
    uv = shutil.which("uv", path=native_path)
    if uv is None:
        pytest.skip("uvが無い環境では実際のキャッシュロックを再現できない")
    which = shutil.which
    prepare(tmp_path, monkeypatch, "full")
    # Windowsは終了後のPIDの世代を後から確かめられないため、起動直後から回収まで同じ世代のハンドルを保持し、終了の前後ど
    # ちらでも同じ所有として回収する。 pyfltr: allow-comment(外部制約)
    pins = process_tree.ProcessIdentityPins()
    request.addfinalizer(pins.close)
    maintenance: list[psutil.Process] = []

    def start() -> int:
        pid = _REAL_START_UV_CACHE_MAINTENANCE()
        maintenance.extend(process_tree.collect_descendants(pid, pins=pins, include_root=True))
        return pid

    monkeypatch.setattr(prune_installation, "start_cache_maintenance", start)
    monkeypatch.setenv("PATH", os.pathsep.join((str(Path(uv).parent), os.environ["PATH"])))
    monkeypatch.setattr(common, "resolve_executable", _REAL_RESOLVE_EXECUTABLE)
    monkeypatch.setattr(common, "run_subprocess", _REAL_RUN_SUBPROCESS)
    monkeypatch.setattr(setup_mise, "find_mise_binary", lambda: None)
    monkeypatch.setattr(shutil, "which", lambda name, path=None: None if name in {"npm", "pnpm"} else which(name, path=path))
    cache = tmp_path / "uv-cache"
    marker = cache / "archive-v0" / "previous-entry"
    marker.mkdir(parents=True)
    monkeypatch.setenv("UV_CACHE_DIR", str(cache))
    monkeypatch.setenv("UV_PYTHON_DOWNLOADS", "never")
    with subprocess.Popen(
        [uv, "run", "--no-project", "--python", sys.executable, "python", "-c", _HOLDER_SCRIPT],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as holder:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "ready"
        result = prune_installation.run()
    assert result.failure is None
    record = state_path("uv-cache-maintenance.json")
    deadline = time.monotonic() + 30
    while (published := helpers.read_published(record)) is None and time.monotonic() < deadline:
        time.sleep(0.2)
    assert published is not None, "独立プロセスが30秒以内に結果を記録しなかった"
    assert json.loads(published)["result"] == "completed"
    assert not marker.exists()
    assert maintenance, "起動直後の独立プロセスの世代を保持できなかった"
    stopped = process_tree.stop_tree(None, known=maintenance, pins=pins)
    assert not stopped.residual and not stopped.unresolved, stopped.descriptions()


def _uv_clean_failure(monkeypatch: pytest.MonkeyPatch, calls: list[list[str]]) -> dict[str, str | None]:
    normal = common.run_subprocess
    failure: dict[str, str | None] = {"stderr": None}

    def execute(command, **kwargs):
        stderr = failure["stderr"]
        if Path(command[0]).stem == "uv" and command[1:] in (["cache", "clean"], ["cache", "prune"]) and stderr is not None:
            calls.append(command)
            return subprocess.CompletedProcess(command, 2, "", stderr)
        return normal(command, **kwargs)

    monkeypatch.setattr(common, "run_subprocess", execute)
    return failure


def test_failed_maintenance_fails_following_updates_until_resolved(tmp_path, monkeypatch):
    _, calls = prepare(tmp_path, monkeypatch, "full")
    failure = _uv_clean_failure(monkeypatch, calls)
    failure["stderr"] = "error: fixture disk failure"
    maintain(monkeypatch, tmp_path)
    failed = prune_installation.run()
    assert failed.failure is not None and "fixture disk failure" in failed.failure
    assert failed.next_action is not None and str(update_log.LOG_PATH) in failed.next_action
    failure["stderr"] = "error: Timeout (30s) when waiting for lock on cache"
    maintain(monkeypatch, tmp_path)
    still_failed = prune_installation.run()
    assert still_failed.failure is not None and "fixture disk failure" in still_failed.failure
    assert "保留" in still_failed.failure and "when waiting for lock" not in still_failed.failure
    failure["stderr"] = None
    maintain(monkeypatch, tmp_path)
    assert prune_installation.run().failure is None


def test_deferred_maintenance_preserves_corrupt_record(tmp_path, monkeypatch, capsys):
    _, calls = prepare(tmp_path, monkeypatch, "full")
    _uv_clean_failure(monkeypatch, calls)["stderr"] = "when waiting for lock on cache"
    state = state_path("uv-cache-maintenance.json")
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text("{", encoding="utf-8")

    maintain(monkeypatch, tmp_path)
    with pytest.raises(SystemExit) as exited:
        post_apply.main(["--prune-only"], runner=lambda: ([], []))

    assert exited.value.code == 1
    assert "整理の独立プロセスの結果を読めません" in capsys.readouterr().err


def test_npm_failure_is_reported_next_update_even_when_uv_defers(tmp_path, monkeypatch, caplog):
    _, calls = prepare(tmp_path, monkeypatch, "full")
    _uv_clean_failure(monkeypatch, calls)["stderr"] = "when waiting for lock on cache"
    run = common.run_subprocess

    def fail_verify(command, **kwargs):
        if command[1:] == ["cache", "verify"]:
            return subprocess.CompletedProcess(command, 1, "", "fixture verify failed")
        return run(command, **kwargs)

    monkeypatch.setattr(common, "run_subprocess", fail_verify)
    assert prune_installation.run().failure is None
    maintain(monkeypatch, tmp_path)
    failed = prune_installation.run()
    assert failed.failure and "fixture verify failed" in failed.failure
    assert ["/fixture/pnpm", "store", "prune"] in calls
    monkeypatch.setattr(common, "run_subprocess", run)
    maintain(monkeypatch, tmp_path)
    with caplog.at_level(logging.INFO):
        assert prune_installation.run().failure is None
    assert "mise・npm・pnpmのキャッシュ整理は完了" in caplog.text


@pytest.mark.skipif(sys.platform != "linux", reason="Linuxのprocfsでロックの保持者を確認する")
def test_uv_lock_holder_in_persistent_log_only(tmp_path, monkeypatch, capsys, host_environ):
    monkeypatch.setenv("HOME", str(tmp_path))
    path = os.pathsep.join(part for part in host_environ()["PATH"].split(os.pathsep) if Path(part).name != "shims")
    uv = shutil.which("uv", path=path)
    assert uv is not None
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(prune_installation, "_UV_LOCK_TIMEOUT_SECONDS", "1")
    log = tmp_path / "update-dotfiles.log"
    monkeypatch.setattr(post_apply, "_UPDATE_LOG_PATH", log)
    for flags in ([], ["--no-cache"]):
        command = [uv, "run", *flags, "--no-project", "--python", sys.executable, "python", "-c", _HOLDER_SCRIPT]
        with subprocess.Popen(command, cwd=tmp_path, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as holder:
            try:
                assert holder.stdout is not None and holder.stdout.readline().strip() == "ready"
                with post_apply._configure_logging():
                    if flags:
                        prune_installation._clean_uv_cache(Path(uv))
                    else:
                        with pytest.raises(prune_installation._InUseError):
                            prune_installation._clean_uv_cache(Path(uv))
                        assert f"保持者: PID {holder.pid} (" in log.read_text(encoding="utf-8")
            finally:
                assert holder.stdin is not None
                holder.stdin.close()
    screen = capsys.readouterr()
    assert not screen.out and not screen.err


def test_deferred_maintenance_is_announced_with_log_path(tmp_path, monkeypatch, capsys):
    _, calls = prepare(tmp_path, monkeypatch, "full")
    detail = "Cache is currently in-use\nerror: Timeout (30s) when waiting for lock on cache"
    _uv_clean_failure(monkeypatch, calls)["stderr"] = detail
    maintain(monkeypatch, tmp_path)
    capsys.readouterr()
    run_prune = prune_installation.run

    def repeat_notice(*, lock):
        result = run_prune(lock=lock)
        assert result.failure is None
        return post_apply_outcome.PostApplyOutcome(notices=(*result.notices, *result.notices))

    monkeypatch.setattr(prune_installation, "run", repeat_notice)
    post_apply.main(["--prune-only"], runner=lambda: pytest.fail("通常の更新工程へ到達した"))
    screen = capsys.readouterr()
    assert not screen.err
    record = prune_installation._record_path(prune_installation._CacheGroup.UV)
    assert record.is_file()
    assert screen.out.splitlines() == [
        f"  prune: uvキャッシュが使用中のため整理を保留しました。整理は次回の更新時に再試行します。詳細: {record}"
    ]
    assert detail in (tmp_path / "update-dotfiles.log").read_text(encoding="utf-8")


def test_unexpected_maintenance_exception_is_logged_and_reported(tmp_path, monkeypatch):
    prepare(tmp_path, monkeypatch, "full")

    def explode(_uv: Path) -> None:
        raise KeyError("fixture-unexpected")

    monkeypatch.setattr(prune_installation, "_clean_uv_cache", explode)
    log = maintain(monkeypatch, tmp_path)
    assert "Traceback" in log and "KeyError: 'fixture-unexpected'" in log
    result = prune_installation.run()
    assert result.failure is not None and "fixture-unexpected" in result.failure


def test_tool_cleanup_holds_update_lock_and_does_not_start_duplicate_cleanup(tmp_path, monkeypatch):
    _, calls = prepare(tmp_path, monkeypatch, "full")
    run = common.run_subprocess

    def check_while_verifying(command, **kwargs):
        if command[1:] == ["cache", "verify"]:
            update_lock = filelock.FileLock(str(state_path("locks/update-dotfiles.lock")), timeout=0, preserve_lock_file=True)
            with pytest.raises(filelock.Timeout):
                update_lock.acquire()
            prune_installation.maintain_caches()
        return run(command, **kwargs)

    monkeypatch.setattr(common, "run_subprocess", check_while_verifying)
    maintain(monkeypatch, tmp_path)
    assert calls.count(["/fixture/npm", "cache", "verify"]) == 1
    assert calls.count(["/fixture/mise", "cache", "prune"]) == 1
    assert json.loads(state_path("tools-cache-maintenance.json").read_text(encoding="utf-8"))["result"] == "completed"


def test_tool_cleanup_is_deferred_when_uv_cleanup_runs_long(tmp_path, monkeypatch):
    _, calls = prepare(tmp_path, monkeypatch, "full")
    monkeypatch.setattr(prune_installation, "_TOOLS_START_BUDGET_SECONDS", -1)
    maintain(monkeypatch, tmp_path)
    assert ["/fixture/npm", "cache", "verify"] not in calls
    assert ["/fixture/mise", "cache", "prune"] not in calls
    assert json.loads(state_path("tools-cache-maintenance.json").read_text(encoding="utf-8"))["result"] == "deferred"
    notices = [notice.message for notice in prune_installation.run().notices]
    assert any("mise・npm・pnpmの整理を保留しました" in message for message in notices)


def test_maintenance_defers_while_update_is_running(tmp_path, monkeypatch):
    _, calls = prepare(tmp_path, monkeypatch, "full")
    lock = state_path("locks/update-dotfiles.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with filelock.FileLock(str(lock), timeout=0, preserve_lock_file=True):
        maintain(monkeypatch, tmp_path)
    assert not [command for command in calls if command[1:3] in (["cache", "clean"], ["cache", "prune"])]
    record = json.loads(state_path("uv-cache-maintenance.json").read_text(encoding="utf-8"))
    assert record["result"] == "deferred"


def test_prune_after_update_starts_maintenance_after_releasing_update_lock(tmp_path, monkeypatch):
    _, calls = prepare(tmp_path, monkeypatch, "full")
    monkeypatch.setattr(post_apply, "_UPDATE_LOG_PATH", tmp_path / "update-dotfiles.log")
    acquirable: list[bool] = []

    def start() -> int:
        try:
            with filelock.FileLock(str(state_path("locks/update-dotfiles.lock")), timeout=0, preserve_lock_file=True):
                acquirable.append(True)
        except filelock.Timeout:
            acquirable.append(False)
        return 4242

    monkeypatch.setattr(prune_installation, "start_cache_maintenance", start)
    post_apply.main(["--prune-only-if-minimal"], runner=lambda: pytest.fail("通常の更新工程へ到達した"))
    assert acquirable == [True]
    assert ["/fixture/mise", "cache", "prune"] not in calls


@pytest.mark.parametrize("cause", ["installation", "start"])
def test_cleanup_failure_without_maintenance_process(tmp_path, monkeypatch, cause):
    _, calls = prepare(tmp_path, monkeypatch, "full")
    if cause == "installation":
        monkeypatch.setattr(common, "find_dotfiles_root", lambda: None)
    else:

        def refuse() -> int:
            raise PermissionError("fixture")

        monkeypatch.setattr(prune_installation, "start_cache_maintenance", refuse)
    result = prune_installation.run()
    assert result.failure is not None
    if cause == "installation":
        assert not calls
    else:
        assert "独立プロセスを起動できません" in result.failure
        assert not [command for command in calls if command[1:2] in (["cache"], ["store"])]


def test_missing_uv_is_not_a_maintenance_failure(tmp_path, monkeypatch):
    _, calls = prepare(tmp_path, monkeypatch, "full")
    monkeypatch.setattr(common, "resolve_executable", lambda name: None)
    assert prune_installation.run().failure is None
    assert UV_CACHE_MAINTENANCE in calls
    maintain(monkeypatch, tmp_path)
    assert json.loads(state_path("uv-cache-maintenance.json").read_text(encoding="utf-8"))["result"] == "none"


def test_breakaway_refusal_is_reported(tmp_path, monkeypatch, caplog):
    prepare(tmp_path, monkeypatch, "full")
    started: list[int] = []

    def popen(_command, **options):
        started.append(options["creationflags"])
        if options["creationflags"] & windows_job.CREATE_BREAKAWAY_FROM_JOB:
            raise PermissionError(5, "アクセスが拒否されました")
        return types.SimpleNamespace(pid=4242, wait=lambda: 0)

    monkeypatch.setattr(prune_installation, "start_cache_maintenance", _REAL_START_UV_CACHE_MAINTENANCE)
    monkeypatch.setattr(prune_installation, "os", types.SimpleNamespace(name="nt"))
    monkeypatch.setattr(windows_job, "subprocess", types.SimpleNamespace(Popen=popen, DEVNULL=subprocess.DEVNULL))
    with caplog.at_level(logging.WARNING):
        assert prune_installation.start_cache_maintenance() == 4242
    assert len(started) == 2 and not started[1] & windows_job.CREATE_BREAKAWAY_FROM_JOB
    assert any("離脱を許可しない" in record.getMessage() for record in caplog.records)


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="Windows Jobの終了が所属プロセスを止める条件を実APIで確かめる")
@pytest.mark.timeout(240)
def test_maintenance_outlives_killing_job_of_its_launcher(tmp_path, monkeypatch, host_environ, request):
    native_path = os.pathsep.join(part for part in host_environ()["PATH"].split(os.pathsep) if Path(part).name != "shims")
    uv = shutil.which("uv", path=native_path)
    assert uv is not None
    prepare(tmp_path, monkeypatch, "minimal")
    cache = tmp_path / "uv-cache"
    marker = cache / "archive-v0" / "previous-entry"
    marker.mkdir(parents=True)
    monkeypatch.setenv("UV_CACHE_DIR", str(cache))
    monkeypatch.setenv("UV_PYTHON_DOWNLOADS", "never")
    monkeypatch.setenv("PATH", os.pathsep.join((str(Path(uv).parent), os.environ["PATH"])))
    record = state_path("uv-cache-maintenance.json")
    starter = "from pytools._internal import prune_installation as p; print(p.start_cache_maintenance(), flush=True)"
    pins = process_tree.ProcessIdentityPins()
    request.addfinalizer(pins.close)
    with subprocess.Popen(
        [uv, "run", "--no-project", "--python", sys.executable, "python", "-c", _HOLDER_SCRIPT],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as holder:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "ready"
        members: list[subprocess.Popen[str]] = []
        try:
            with windows_job.WindowsJob() as job:

                def member(command: list[str]) -> subprocess.Popen[str]:
                    process = subprocess.Popen(
                        command, stdout=subprocess.PIPE, text=True, creationflags=windows_job.CREATE_SUSPENDED
                    )
                    members.append(process)
                    # _handleはWindows版CPythonの属性であり、Linux上の型検査からは解決できない。
                    # pyfltr: allow-comment(外部制約)
                    job.assign_suspended(
                        int(typing.cast(typing.Any, process)._handle),
                        process.pid,
                    )
                    return process

                launcher = member([sys.executable, "-c", starter])
                unbroken = member([sys.executable, "-c", "import time; time.sleep(600)"])
                output, _ = launcher.communicate(timeout=60)
                assert launcher.returncode == 0, output
                maintenance = psutil.Process(int(output.strip()))
                owned = process_tree.collect_descendants(maintenance.pid, pins=pins, include_root=True)
                assert owned, "独立プロセスの世代を保持できなかった"

                def reap_maintenance() -> None:
                    stopped = process_tree.stop_tree(None, known=owned, pins=pins)
                    assert not stopped.residual and not stopped.unresolved, stopped.descriptions()

                request.addfinalizer(reap_maintenance)

            unbroken.wait(timeout=30)
            assert maintenance.is_running(), "Jobの終了とともに独立プロセスが止まった"
            assert not record.exists(), "独立プロセスがJobの終了前に整理を終え、Jobの終了後の生存を確かめられない"
        finally:
            for process in members:
                if process.poll() is None:
                    process.kill()
                process.communicate()
    deadline = time.monotonic() + 60
    while (published := helpers.read_published(record)) is None and time.monotonic() < deadline:
        time.sleep(0.2)
    assert published is not None, "独立プロセスが60秒以内に結果を記録しなかった"
    assert json.loads(published)["result"] == "completed"
    assert not marker.exists()


@pytest.mark.parametrize(
    ("active", "create_tmp", "old_remains", "status"),
    [
        (False, True, False, prune_installation.MaintenanceResult.COMPLETED),
        (True, True, True, prune_installation.MaintenanceResult.DEFERRED),
        (False, False, False, prune_installation.MaintenanceResult.NONE),
    ],
)
def test_clean_caches_removes_old_rustup_tmp_only_when_idle(tmp_path, monkeypatch, active, create_tmp, old_remains, status):
    home = tmp_path / "rustup"
    monkeypatch.setenv("RUSTUP_HOME", str(home))
    monkeypatch.setattr(prune_installation.setup_mise, "find_mise_binary", lambda: None)
    monkeypatch.setattr(prune_installation.shutil, "which", lambda _name: None)
    running = {"name": "rustup.exe" if active else "cargo.exe"}
    monkeypatch.setattr(prune_installation.psutil, "process_iter", lambda _attrs: [types.SimpleNamespace(info=running)])
    old, fresh = home / "tmp/old_dir", home / "tmp/fresh_dir"
    if create_tmp:
        old.mkdir(parents=True)
        fresh.mkdir()
        stamp = time.time() - 2 * 86_400
        os.utime(old, (stamp, stamp))

    assert prune_installation.clean_caches()[0] is status
    assert old.exists() is old_remains
    assert fresh.exists() is create_tmp


def test_clean_caches_keeps_unsafe_rustup_root(tmp_path, monkeypatch):
    monkeypatch.setenv("RUSTUP_HOME", str(tmp_path))
    monkeypatch.setattr(prune_installation.common, "find_dotfiles_root", lambda: tmp_path)
    monkeypatch.setattr(prune_installation.setup_mise, "find_mise_binary", lambda: None)
    monkeypatch.setattr(prune_installation.shutil, "which", lambda _name: None)
    old = tmp_path / "tmp/unrelated"
    old.mkdir(parents=True)
    stamp = time.time() - 2 * 86_400
    os.utime(old, (stamp, stamp))

    assert prune_installation.clean_caches() == (prune_installation.MaintenanceResult.NONE, "")
    assert old.is_dir()


@pytest.mark.parametrize(
    ("uv", "tools", "expected"),
    [
        ("completed", "completed", []),
        ("deferred", "completed", ["uv"]),
        ("completed", "failed", ["tools"]),
        ("failed", "deferred", ["uv", "tools"]),
        ("broken", "completed", ["uv"]),
        ("completed", "missing", ["tools"]),
        ("yesterday", "future", ["uv", "tools"]),
    ],
)
def test_automatic_cache_maintenance_retries_only_pending_groups(tmp_path, monkeypatch, uv, tools, expected):
    _, calls = prepare(tmp_path, monkeypatch, "full")
    monkeypatch.setenv("UPDATE_DOTFILES_PUBLISHED_HEAD", "a" * 40)
    monkeypatch.delenv("UPDATE_DOTFILES_FORCE_PRUNE", raising=False)
    cleaned = []

    def clean(group):
        cleaned.append(group)
        return prune_installation.MaintenanceResult.COMPLETED, ""

    monkeypatch.setattr(prune_installation, "clean_uv_cache", lambda: clean("uv"))
    monkeypatch.setattr(prune_installation, "clean_caches", lambda: clean("tools"))
    for group, result in (("uv", uv), ("tools", tools)):
        path = state_path(f"{group}-cache-maintenance.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        now = datetime.datetime.now(datetime.UTC)
        if result == "missing":
            continue
        if result == "broken":
            path.write_text("{", encoding="utf-8")
            continue
        if result in {"future", "yesterday"}:
            now += datetime.timedelta(days=1 if result == "future" else -1)
            result = "completed"
        path.write_text(json.dumps({"result": result, "finished_at": now.isoformat(), "detail": ""}), encoding="utf-8")
    prune_installation.run()
    assert calls.count(UV_CACHE_MAINTENANCE) == int(bool(expected))
    if expected:
        maintain(monkeypatch, tmp_path)
    assert cleaned == expected
    monkeypatch.setenv("UPDATE_DOTFILES_FORCE_PRUNE", "1")
    prune_installation.run()
    assert calls.count(UV_CACHE_MAINTENANCE) == 1 + int(bool(expected))
    maintain(monkeypatch, tmp_path)
    assert cleaned == [*expected, "uv", "tools"]
