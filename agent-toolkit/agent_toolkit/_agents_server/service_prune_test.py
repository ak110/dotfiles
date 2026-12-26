import contextlib
import json
import os
import pathlib
import signal
import subprocess
import sys
import threading
import time
from typing import Any

import psutil
import pytest

from agent_toolkit._agents_server import (
    service_prune,
    service_rpc,
    service_transport,
)
from agent_toolkit._common import agents_generation_index, file_lock, session_layout, session_registry, session_registry_records
from agent_toolkit._testing import legacy_registry, legacy_status_files
from agent_toolkit._testing.legacy_registry import own_as
from agent_toolkit._testing.service_index_support import OldRegistry, hold_alive

pytestmark = pytest.mark.real_host

_DEAD = "999999999:1"


@pytest.mark.timeout(60)
def test_idle_accepting_service_is_ended(tmp_path: pathlib.Path) -> None:
    directory = _area(tmp_path)
    process = _spawn("import time; print('ready', flush=True); time.sleep(120)")
    try:
        registry = OldRegistry(directory)
        registry.reserve("current", directory, "1.0.0")
        identity = service_transport.process_identity(process.pid)
        registry.publish("current", endpoint="unused", process=identity, server_instance=_instance(process.pid))

        report = service_prune.prune(directory, wait_seconds=5.0, signal_wait_seconds=5.0, candidates=[])

        assert len(report.stopped) == 1 and not report.kept
        process.wait()
    finally:
        process.kill()
        process.wait()


@pytest.mark.timeout(60)
@pytest.mark.skipif(os.name == "nt", reason="Windowsは担当を持つ受付先へシグナルを送らない")
def test_accepting_service_with_a_running_agent_is_asked_to_end_and_kept(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = _area(tmp_path)
    asked = tmp_path / "asked"
    process = _spawn(
        "import pathlib, signal, time;"
        f" signal.signal(signal.SIGTERM, lambda *_: pathlib.Path({str(asked)!r}).touch());"
        " print('ready', flush=True)\nwhile True: time.sleep(0.1)"
    )
    try:
        instance = _instance(process.pid)
        registry = OldRegistry(directory)
        registry.reserve("current", directory, "1.0.0")
        identity = service_transport.process_identity(process.pid)
        registry.publish("current", endpoint="unused", process=identity, server_instance=instance)
        _record(tmp_path, monkeypatch, instance, legacy_registry.PublicationState.PENDING_RUNNING)

        report = service_prune.prune(directory, wait_seconds=0.0, signal_wait_seconds=1.0, candidates=[])

        assert not report.stopped and len(report.kept) == 1
        assert report.kept[0][1].startswith("実行中か自動再開を待つ担当")
        while not asked.exists():
            time.sleep(0.01)
        assert process.poll() is None
    finally:
        process.kill()
        process.wait()


def test_prune_reports_a_generation_after_accepted_retirement(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with agents_generation_index.locked_index(tmp_path):
        pass
    target = {"generation": "G1", "version": "1.0.0", "process": _DEAD}
    monkeypatch.setattr(service_prune, "_targets", lambda *_args: [target])
    requests = []

    def request_shutdown(received: dict[str, Any]) -> list[str]:
        requests.append(received)
        return []

    monkeypatch.setattr(service_prune, "_request_shutdown", request_shutdown)
    monkeypatch.setattr(service_transport, "process_alive", lambda _process: False)

    report = service_prune.prune(tmp_path)

    assert requests == [target]
    assert report.stopped == ["1.0.0（pid 999999999）"]
    assert not report.kept


def test_forget_exited_removes_only_discovery_files_of_exited_processes(tmp_path: pathlib.Path) -> None:
    alive = service_transport.process_identity(os.getpid())
    generations = {
        "current": {"epoch": 3, "ready": True, "process": _DEAD, "version": "3"},
        "killed": {"epoch": 2, "ready": True, "process": _DEAD, "version": "2"},
        "restored": {"epoch": 4, "ready": False, "process": _DEAD, "version": "1"},
        "running": {"epoch": 1, "ready": True, "process": alive, "version": "0"},
        "reserved": {"epoch": 5, "ready": False, "version": "4"},
    }
    for name, entry in generations.items():
        entry.update(generation=name, root=str(tmp_path), endpoint="unused")
    with agents_generation_index.locked_index(tmp_path) as data:
        data.update(current="current", next_epoch=6, generations=generations)
    (tmp_path / "killed.json").write_text(json.dumps({"process": _DEAD}), encoding="utf-8")
    (tmp_path / "killed.load.json").write_text("{}", encoding="utf-8")
    (tmp_path / "killed.stderr.log").write_text("diagnostics", encoding="utf-8")

    registry = OldRegistry(tmp_path)
    assert registry.forget_exited() == 1
    assert registry.forget_exited() == 0

    assert registry.generations() == {name: {**entry} for name, entry in generations.items()}
    assert not (tmp_path / "killed.json").exists() and not (tmp_path / "killed.load.json").exists()
    assert (tmp_path / "killed.stderr.log").exists()


@pytest.mark.parametrize("blocked", [(), ("old.json",), ("old.load.json",), ("old.json", "old.load.json")])
def test_forget_unpublished_counts_only_generations_with_a_deletion(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, blocked: tuple[str, ...]
) -> None:
    registry = OldRegistry(tmp_path)
    registry.reserve("old", tmp_path, "1")
    receipt = tmp_path / "old.json"
    load = tmp_path / "old.load.json"
    receipt.write_text(json.dumps({"process": _DEAD}), encoding="utf-8")
    load.write_text("{}", encoding="utf-8")
    unlink = pathlib.Path.unlink

    def restricted(path: pathlib.Path, missing_ok: bool = False) -> None:
        if path.parent == tmp_path and path.name in blocked:
            raise PermissionError(path)
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(pathlib.Path, "unlink", restricted)
    assert registry.forget_exited() == (0 if len(blocked) == 2 else 1)
    assert registry.forget_exited() == 0
    assert {path.name for path in (receipt, load) if path.exists()} == set(blocked)


@pytest.mark.parametrize("published", [False, True])
@pytest.mark.parametrize("bad_name", ["a", "b"])
@pytest.mark.parametrize("broken", ["{}", "[]", '{"process":null}', '{"process":"invalid"}'])
def test_prune_all_protects_unreadable_successor_and_continues(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, broken: str, bad_name: str, *, published: bool
) -> None:
    monkeypatch.setattr(service_prune, "_service_processes", list)
    base, other = _isolated(tmp_path)
    registry = OldRegistry(base)
    for name in ("a", "b", "current"):
        registry.reserve(name, tmp_path, "1")
        if published or name == "current":
            registry.publish(name, endpoint="unused", process=_DEAD)
    files = {}
    for name in ("a", "b"):
        files[base / f"{name}.json"] = broken if name == bad_name else json.dumps({"process": _DEAD})
        files[base / f"{name}.load.json"] = "{}"
    for path, content in files.items():
        path.write_text(content, encoding="utf-8")

    results = dict(service_prune.prune_all(base, wait_seconds=0.0))

    assert isinstance(results[base], ValueError)
    assert {path: path.read_text(encoding="utf-8") for path in files} == files
    report = results[other]
    assert isinstance(report, service_prune.PruneReport) and report.removed


def test_old_version_without_retire_request_reports_reason_without_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    def unsupported(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("未対応の操作: request_retire")

    signals: list[tuple[int, int]] = []
    monkeypatch.setattr(service_rpc, "request_sync", unsupported)
    monkeypatch.setattr(os, "kill", lambda pid, signum: signals.append((pid, signum)))

    reason = service_prune._request_shutdown({"generation": "G", "process": "4242:1", "endpoint": "unused"})  # noqa: SLF001

    assert isinstance(reason, str) and "旧バージョン" in reason
    assert not signals


_IGNORE_TERM = (
    "import signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True); time.sleep(120)"
)
_WITH_CHILD = (
    "import subprocess, sys, time; child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)']);"
    " print('ready', flush=True); time.sleep(120)"
)


def _instance(pid: int) -> str:
    return f"20261221T000000000000-{pid}-0123abcd"


def _spawn(code: str) -> subprocess.Popen[str]:
    process = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)  # noqa: S603
    assert process.stdout is not None and process.stdout.readline() == "ready\n"
    process.stdout.close()
    threading.Thread(target=process.wait, daemon=True).start()
    return process


def _old_generation(directory: pathlib.Path, process: subprocess.Popen[str]) -> tuple[str, str]:
    identity = service_transport.process_identity(process.pid)
    instance = _instance(process.pid)
    registry = OldRegistry(directory)
    registry.reserve("old", directory, "1.0.0")
    registry.publish("old", endpoint="\0agent-toolkit-prune-test-unreachable", process=identity, server_instance=instance)
    registry.reserve("current", directory, "1.0.1")
    registry.publish("current", endpoint="unused", process=service_transport.process_identity(os.getpid()))
    return identity, instance


def _record(
    state_root: pathlib.Path, monkeypatch: pytest.MonkeyPatch, instance: str, state: legacy_registry.PublicationState
) -> str:
    session_id = "prune-test-session"
    with monkeypatch.context() as patch:
        own_as(patch, instance)
        legacy_registry.publish(session_id, state=state, turn_seq=1, state_root=state_root)
    return session_id


def _area(tmp_path: pathlib.Path) -> pathlib.Path:
    directory = tmp_path / "services" / "agents-server"
    directory.mkdir(parents=True)
    return directory


def _prune_ignoring_term(directory: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> service_prune.PruneReport:
    wait_exit = service_prune._wait_exit
    term_pending = True

    def wait_after_kill(targets: list[Any], seconds: float) -> list[Any]:
        nonlocal term_pending
        if targets and seconds and term_pending:
            term_pending = False
            return wait_exit(targets, 0.0)
        return wait_exit(targets, seconds)

    monkeypatch.setattr(service_prune, "_wait_exit", wait_after_kill)
    return service_prune.prune(directory, wait_seconds=0.0, candidates=[])


@pytest.mark.timeout(60)
@pytest.mark.skipif(
    os.name == "nt", reason="実プロセスへのシグナルと接続の観測をLinuxで確かめる。Windowsの停止はCIで別に確かめる"
)
def test_unused_old_generation_that_ignores_termination_is_stopped(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = _area(tmp_path)
    process = _spawn(_IGNORE_TERM)
    try:
        _old_generation(directory, process)

        report = _prune_ignoring_term(directory, monkeypatch)

        assert process.wait() == -9
        assert report.stopped == report.forced == [f"1.0.0（pid {process.pid}）"]
        assert not report.kept
        assert "終了1件（うち強制終了1件）" in (report.summary() or "")
        current = OldRegistry(directory).current()
        assert current is not None and current["generation"] == "current"
    finally:
        process.kill()
        process.wait()


@pytest.mark.timeout(60)
@pytest.mark.skipif(os.name == "nt", reason="実プロセスへのシグナルと子プロセスの観測をLinuxで確かめる")
@pytest.mark.parametrize(
    ("code", "state", "reason"),
    [
        pytest.param(
            _IGNORE_TERM, legacy_registry.PublicationState.PENDING_RUNNING, "実行中か自動再開を待つ担当", id="running"
        ),
        pytest.param(
            _IGNORE_TERM, legacy_registry.PublicationState.PENDING_COMPLETED, "実行中か自動再開を待つ担当", id="auto-resume"
        ),
        pytest.param(
            _IGNORE_TERM, legacy_registry.PublicationState.RESULT_COMPLETED, "ファイルに公開していない結果", id="result"
        ),
        pytest.param(_WITH_CHILD, None, "子プロセス1件", id="child"),
    ],
)
def test_old_generation_in_use_is_kept(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    code: str,
    state: legacy_registry.PublicationState | None,
    reason: str,
) -> None:
    directory = _area(tmp_path)
    process = _spawn(code)
    try:
        _identity, instance = _old_generation(directory, process)
        if state is not None:
            _record(tmp_path, monkeypatch, instance, state)

        report = service_prune.prune(directory, wait_seconds=0.0, signal_wait_seconds=1.0, candidates=[])

        assert process.poll() is None
        assert not report.stopped
        assert len(report.kept) == 1 and report.kept[0][1].startswith(reason)
        assert not OldRegistry(directory).generations()["old"].get("retired")
    finally:
        for child in psutil.Process(process.pid).children(recursive=True):
            child.kill()
        process.kill()
        process.wait()


@pytest.mark.timeout(60)
@pytest.mark.skipif(os.name == "nt", reason="実プロセスへのシグナルをLinuxで確かめる")
@pytest.mark.parametrize("reason", ["stopped", "retention_expired"])
def test_old_generation_with_only_released_records_is_stopped(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, reason: session_registry_records.ReleaseReason
) -> None:
    directory = _area(tmp_path)
    process = _spawn(_IGNORE_TERM)
    try:
        _identity, instance = _old_generation(directory, process)
        session_id = _record(tmp_path, monkeypatch, instance, legacy_registry.PublicationState.RESULT_COMPLETED)
        legacy_registry.release(session_id, reason=reason, state_root=tmp_path)
        assert session_registry.resolve(session_id, state_root=tmp_path).server_instance == instance

        report = _prune_ignoring_term(directory, monkeypatch)

        assert not report.kept
        assert report.forced == [f"1.0.0（pid {process.pid}）"]
        assert process.wait() == -9
    finally:
        process.kill()
        process.wait()


def _change_result(result: pathlib.Path, change: str) -> None:
    (marker,) = session_layout.published_markers_directory(result.parent, result.stem).glob("1-*")
    dedicated = result.with_suffix(f".{marker.name}.json")
    contents = {
        "collected": None,
        "other-turn-plain": {"status": "completed", "turn_seq": 2, "finalized_at": "v", "agent_message": "次"},
        "broken-plain": "{",
        "plain-missing-end": {"status": "completed", "turn_seq": 1},
        "dedicated-missing-end": {"status": "completed", "turn_seq": 1},
        "dedicated-mismatch": {"status": "completed", "turn_seq": 1, "finalized_at": "u", "agent_message": "別"},
    }
    content = contents[change]
    target = dedicated if change.startswith("dedicated-") else result
    if target is dedicated or content is None:
        result.unlink()
    if content is not None:
        target.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")


@pytest.mark.timeout(60)
@pytest.mark.skipif(os.name == "nt", reason="実プロセスへのシグナルをLinuxで確かめる")
@pytest.mark.parametrize("change", ["readable", "collected", "other-turn-plain"])
def test_published_result_stays_readable_after_stop(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    directory = _area(tmp_path)
    process = _spawn(_IGNORE_TERM)
    try:
        _identity, instance = _old_generation(directory, process)
        session_id = _record(tmp_path, monkeypatch, instance, legacy_registry.PublicationState.RESULT_COMPLETED)
        result = session_layout.results_directory("root-session", tmp_path) / f"{session_id}.json"
        result.parent.mkdir(parents=True)
        legacy_status_files.publish_result(
            result, {"status": "completed", "turn_seq": 1, "finalized_at": "t", "agent_message": "済"}
        )
        if change != "readable":
            _change_result(result, change)

        report = _prune_ignoring_term(directory, monkeypatch)

        assert process.wait() == -9
        assert report.forced == [f"1.0.0（pid {process.pid}）"]
        assert change != "readable" or json.loads(result.read_text(encoding="utf-8"))["agent_message"] == "済"
    finally:
        process.kill()
        process.wait()


def _isolated(tmp_path: pathlib.Path, name: str = "a" * 64) -> tuple[pathlib.Path, pathlib.Path]:
    base = tmp_path / "services" / "agents-server"
    base.mkdir(parents=True, exist_ok=True)
    directory = base.with_name(f"{base.name}-isolated-{name}")
    registry = OldRegistry(directory)
    registry.reserve("old", tmp_path / "gone", "1.0.0")
    registry.publish("old", endpoint="unused", process=_DEAD, server_instance=_instance(999999999))
    (directory / "old.json").write_text(json.dumps({"process": _DEAD}), encoding="utf-8")
    (directory / "old.stderr.log").write_text("diagnostics", encoding="utf-8")
    (directory / "owners").mkdir()
    (directory / "owners" / "x.json").write_text(json.dumps({"process": _DEAD}), encoding="utf-8")
    (directory / "startup.lock").touch()
    _quiet(directory)
    return base, directory


def _quiet(directory: pathlib.Path) -> None:
    old = time.time() - 3600
    os.utime(directory / "generations.json", (old, old))


def test_used_up_isolated_area_is_removed(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service_prune, "_service_processes", list)
    base, directory = _isolated(tmp_path)
    leftover = base.with_name(f".{directory.name}.removing-0000")
    leftover.mkdir()

    results = dict(service_prune.prune_all(base, wait_seconds=0.0))

    assert not directory.exists() and not leftover.exists()
    report = results[directory]
    assert isinstance(report, service_prune.PruneReport) and report.removed
    assert sorted(path.name for path in base.parent.iterdir()) == ["agents-server"]


@pytest.mark.skipif(os.name == "nt", reason="生存の印はLinuxだけが置く")
def test_isolated_area_with_live_service_or_recent_start_is_kept(tmp_path: pathlib.Path) -> None:
    base, directory = _isolated(tmp_path)
    with hold_alive(directory, "4242:1"):
        assert service_prune.remove_unused(directory, []) == "生存の印を持つ管理サービスがある"
    with agents_generation_index.locked_index(directory) as data:
        data["generations"]["old"]["process"] = service_transport.process_identity(os.getpid())
    _quiet(directory)
    assert service_prune.remove_unused(directory, []) == "記録されたプロセスが稼働中"
    with agents_generation_index.locked_index(directory) as data:
        data["generations"]["old"]["process"] = _DEAD
    assert service_prune.remove_unused(directory, []) == "世代索引が最近書かれた（起動の途中でありえる）"
    _quiet(directory)
    assert service_prune.remove_unused(directory, [(4242, ["python", "service.py", str(directory), "old"])]) == (
        "管理サービスが稼働中（pid 4242）"
    )
    with (directory / "startup.lock").open("a+", encoding="utf-8") as handle:
        file_lock.acquire_lock(handle)
        assert service_prune.remove_unused(directory, []) == "startup.lockを取れない（起動か公開の途中）"
        file_lock.release_lock(handle)
    assert directory.is_dir()
    assert service_prune.remove_unused(directory, []) is None
    assert not directory.exists()


@pytest.mark.skipif(os.name == "nt", reason="Windowsは開いたロックを含む領域を移せないため、この順序が起きない")
def test_index_lock_taken_across_area_removal_is_retaken_in_recreated_area(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _base, directory = _isolated(tmp_path)
    original = file_lock.acquire_lock
    removed = []

    def acquire(handle: Any, **kwargs: Any) -> None:
        if not removed:
            removed.append("removing")
            removed[0] = service_prune.remove_unused(directory, [])
        original(handle, **kwargs)

    monkeypatch.setattr(file_lock, "acquire_lock", acquire)
    registry = OldRegistry(directory)
    registry.reserve("new", tmp_path, "2.0.0")

    assert removed == [None]
    assert OldRegistry(directory).generations()["new"]["epoch"] == 1


def _registry_file(state_root: pathlib.Path, name: str) -> pathlib.Path:
    directory = session_registry.registry_directory(state_root)
    directory.mkdir(parents=True, exist_ok=True)
    return directory / name


@pytest.mark.linux_vm
@pytest.mark.timeout(60)
@pytest.mark.skipif(os.name == "nt", reason="実プロセスへのシグナルと読取拒否のアクセス権をLinuxで確かめる")
@pytest.mark.parametrize(
    "damage", ["broken", "denied", "broken-plain", "plain-missing-end", "dedicated-missing-end", "dedicated-mismatch"]
)
def test_unverifiable_registry_or_result_keeps_old_generation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    if damage == "denied" and os.geteuid() == 0:
        pytest.skip("rootユーザーはアクセス権に関係なく読める")
    directory = _area(tmp_path)
    process = _spawn(_IGNORE_TERM)
    try:
        _identity, instance = _old_generation(directory, process)
        if damage == "broken":
            _registry_file(tmp_path, "broken.json").write_text("{", encoding="utf-8")
            expected = "登録簿の記録を読めない（broken）"
        elif damage == "denied":
            session_id = _record(tmp_path, monkeypatch, instance, legacy_registry.PublicationState.PENDING_RUNNING)
            _registry_file(tmp_path, f"{session_id}.json").chmod(0)
            expected = f"登録簿の記録を読めない（{session_id}）"
        else:
            session_id = _record(tmp_path, monkeypatch, instance, legacy_registry.PublicationState.RESULT_COMPLETED)
            result = session_layout.results_directory("root-session", tmp_path) / f"{session_id}.json"
            result.parent.mkdir(parents=True)
            legacy_status_files.publish_result(
                result, {"status": "completed", "turn_seq": 1, "finalized_at": "t", "agent_message": "済"}
            )
            _change_result(result, damage)
            expected = f"ファイルの結果を読めない（{session_id}）"

        report = service_prune.prune(directory, wait_seconds=0.0, signal_wait_seconds=1.0, candidates=[])

        assert process.poll() is None
        assert not report.stopped
        assert report.kept == [(f"1.0.0（pid {process.pid}）", expected)]
        assert not OldRegistry(directory).generations()["old"].get("retired")
    finally:
        for path in session_registry.registry_directory(tmp_path).glob("*.json"):
            path.chmod(0o600)
        process.kill()
        process.wait()


def _in_use_target(name: str) -> str:
    return (
        "import signal, socket, subprocess, sys, threading, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "server = socket.socket(socket.AF_UNIX); server.bind('\\0' + sys.argv[1]); server.listen()\n"
        "kept = []\n"
        "def serve():\n"
        "    while True:\n"
        "        connection, _ = server.accept(); kept.append(connection); connection.sendall(b'x')\n"
        "threading.Thread(target=serve, daemon=True).start()\n"
        "signal.signal(signal.SIGUSR1, lambda *_: kept.append("
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])))\n"
        "print('ready', flush=True)\n"
        "while True: time.sleep(1)\n"
    )


def _spawn_with(code: str, *args: str) -> subprocess.Popen[str]:
    process = subprocess.Popen([sys.executable, "-c", code, *args], stdout=subprocess.PIPE, text=True)  # noqa: S603
    assert process.stdout is not None and process.stdout.readline() == "ready\n"
    process.stdout.close()
    threading.Thread(target=process.wait, daemon=True).start()
    return process


@pytest.mark.timeout(60)
@pytest.mark.skipif(os.name == "nt", reason="実プロセスへのシグナル・子プロセス・unixソケットの接続をLinuxで確かめる")
@pytest.mark.parametrize("stage", ["before-term", "before-kill"])
@pytest.mark.parametrize("use", ["record", "connection", "child"])
def test_use_appearing_after_previous_check_stops_the_next_signal(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stage: str, use: str
) -> None:
    directory = _area(tmp_path)
    name = f"agent-toolkit-prune-test-{os.getpid()}-{stage}-{use}"
    process = _spawn_with(_in_use_target(name), name)
    clients: list[Any] = []
    try:
        _identity, instance = _old_generation(directory, process)
        original = service_prune._hold_reason  # noqa: SLF001
        calls = []
        appear_at = 2 if stage == "before-term" else 3

        def hold_reason(*args: Any) -> str | None:
            calls.append(1)
            if len(calls) == appear_at:
                if use == "record":
                    _record(tmp_path, monkeypatch, instance, legacy_registry.PublicationState.PENDING_RUNNING)
                elif use == "connection":
                    import socket

                    client = socket.socket(socket.AF_UNIX)
                    client.connect("\0" + name)
                    assert client.recv(1) == b"x"
                    clients.append(client)
                else:
                    os.kill(process.pid, signal.SIGUSR1)
                    while not psutil.Process(process.pid).children():
                        time.sleep(0.05)
            return original(*args)

        monkeypatch.setattr(service_prune, "_hold_reason", hold_reason)
        if use == "connection":
            monkeypatch.setattr(service_prune, "_CONNECTION_SETTLE_SECONDS", 0.0)

        report = service_prune.prune(directory, wait_seconds=0.0, signal_wait_seconds=0.0, candidates=[])

        assert len(calls) == appear_at
        assert process.poll() is None
        assert not report.stopped and not report.forced
        expected = {"record": "実行中か自動再開を待つ担当", "connection": "外部からの接続1件", "child": "子プロセス1件"}[use]
        prefix = "SIGTERMの後に" if stage == "before-kill" else ""
        assert len(report.kept) == 1 and report.kept[0][1].startswith(prefix + expected)
    finally:
        for client in clients:
            client.close()
        with contextlib.suppress(psutil.NoSuchProcess):
            for child in psutil.Process(process.pid).children(recursive=True):
                child.kill()
        process.kill()
        process.wait()


@pytest.mark.timeout(60)
@pytest.mark.skipif(os.name == "nt", reason="実プロセスへのシグナルをLinuxで確かめる")
@pytest.mark.parametrize("reused", ["before-check", "after-check"])
def test_reused_pid_receives_no_signal(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, reused: str) -> None:
    directory = _area(tmp_path)
    process = _spawn(_IGNORE_TERM)
    try:
        identity, _instance = _old_generation(directory, process)
        if reused == "before-check":
            original_identity = service_transport.process_identity
            original_hold = service_prune._hold_reason  # noqa: SLF001
            after_first: list[int] = []

            def hold_reason(*args: Any) -> str | None:
                after_first.append(1)
                return original_hold(*args)

            def process_identity(pid: int) -> str:
                if pid == process.pid and after_first:
                    return f"{pid}:reused"
                return original_identity(pid)

            monkeypatch.setattr(service_prune, "_hold_reason", hold_reason)
            monkeypatch.setattr(service_transport, "process_identity", process_identity)
        else:
            original_terminate = psutil.Process.terminate

            def terminate(self: psutil.Process) -> None:
                identity: Any = self
                pid, started = identity._ident  # noqa: SLF001
                identity._ident = (pid, started - 1.0)  # noqa: SLF001
                original_terminate(self)

            monkeypatch.setattr(psutil.Process, "terminate", terminate)

        signals: list[int] = []
        kill = os.kill

        def observe_signal(pid: int, sig: int) -> None:
            if pid == process.pid and sig:
                signals.append(sig)
            kill(pid, sig)

        with monkeypatch.context() as patch:
            patch.setattr(os, "kill", observe_signal)
            report = service_prune.prune(directory, wait_seconds=0.0, signal_wait_seconds=0.0, candidates=[])

        assert process.poll() is None and not signals
        assert not report.forced
        current = OldRegistry(directory).current()
        assert current is not None and current["generation"] == "current" and not current.get("retired")
        assert OldRegistry(directory).generations()["old"]["process"] == identity
    finally:
        process.kill()
        process.wait()
