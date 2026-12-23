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
    retained_results,
    service_prune,
    service_rpc,
    service_shutdown_order_test,
    service_transport,
    service_types,
)
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import agents_generation_index, file_lock, service_alive, session_layout, session_registry
from agent_toolkit._testing import service_lifetime

pytestmark = pytest.mark.real_host

_DEAD = "999999999:1"


def _hello(environment: dict[str, str], tmp_path: pathlib.Path, connection_id: str) -> dict[str, Any]:
    return {"environment": environment, "cwd": str(tmp_path), "connection_id": connection_id}


@pytest.mark.timeout(60)
@pytest.mark.skipif(os.name == "nt", reason="記録から外れた起動を起動形で見つける経路をLinuxの実プロセスで確かめる")
def test_prune_stops_unrecorded_service_only_after_its_conversation_ends(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """記録から外れ、アイドル終了も遠い起動は、MCP接続を持つ間は残り、接続が終わると終了する。  pyfltr: allow-comment

    2026-12-05のeuryaleで、受付先でない旧世代がSIGTERMを受けても終了せず、何を保持していたかも記録に無かった。
    2026-12-15のCIで、終了したプロセスで上書きした受付を常駐の巡回が取り戻し、「現在の受付先」として残って失敗した。
    """
    state_root, environment, caller, directory = service_shutdown_order_test._idle_caller(tmp_path, isolated=True)  # noqa: SLF001
    source, _retained, processes = service_shutdown_order_test._launchable_source(  # noqa: SLF001
        tmp_path, monkeypatch, setup="service._IDLE_SECONDS = 3600.0"
    )
    # pyfltr: allow-comment 上書きした起動は生存させる。
    # pyfltr: allow-comment 終了した起動の上書きは、常駐の巡回が受付を取り戻す（_reclaim_acceptance）。
    overwriter = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])  # noqa: S603
    try:
        with service_lifetime.guard(state_root):
            owner = service_forward_start(caller, source)
            with service_transport.connect(owner["endpoint"], owner["process"]) as peer:
                service_transport.send(peer, _hello(environment, tmp_path, "prune-test"))
                assert peer.poll(None) and service_transport.receive(peer) == {"ready": True, "protocol": 1}
                service_shutdown_order_test._initialize_mcp(peer, "prune-test")  # noqa: SLF001
                with agents_generation_index.locked_index(directory) as data:
                    data["generations"][owner["generation"]].update(process=service_transport.process_identity(overwriter.pid))
                (directory / f"{owner['generation']}.json").unlink()

                report = service_prune.prune(directory, wait_seconds=1.0)

                assert not report.stopped
                assert "外部からの接続1件" in [reason for _label, reason in report.kept]
                assert processes[0].poll() is None
            # 最初の要求で予約された退役が、接続の終了後に完了する。  pyfltr: allow-comment
            assert processes[0].wait() == 0
    finally:
        overwriter.kill()
        overwriter.wait()


def service_forward_start(caller: Any, source: pathlib.Path) -> service_types.GenerationTarget:
    from agent_toolkit._agents_server import service_forward

    return service_forward.ensure_service(caller, source)


@pytest.mark.timeout(60)
def test_idle_accepting_service_ends_even_with_an_open_connection(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """開いたままの古いセッションが接続していても、担当を持たない受付先は更新で終わる。  pyfltr: allow-comment"""
    state_root, environment, caller, directory = service_shutdown_order_test._idle_caller(tmp_path, isolated=True)  # noqa: SLF001
    source, _retained, processes = service_shutdown_order_test._launchable_source(  # noqa: SLF001
        tmp_path, monkeypatch, setup="service._IDLE_SECONDS = 3600.0"
    )
    with service_lifetime.guard(state_root):
        owner = service_forward_start(caller, source)
        with service_transport.connect(owner["endpoint"], owner["process"]) as peer:
            service_transport.send(peer, _hello(environment, tmp_path, "prune-test"))
            assert peer.poll(None) and service_transport.receive(peer) == {"ready": True, "protocol": 1}
            service_shutdown_order_test._initialize_mcp(peer, "prune-test")  # noqa: SLF001

            report = service_prune.prune(directory)

        assert len(report.stopped) == 1 and not report.kept
        processes[0].wait()
        assert not service_transport.process_alive(owner["process"])


@pytest.mark.timeout(60)
@pytest.mark.skipif(os.name == "nt", reason="Windowsは担当を持つ受付先へシグナルを送らない")
def test_accepting_service_with_a_running_agent_is_asked_to_end_and_kept(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """担当を持つ受付先には終了を求めるだけにし、SIGKILLを送らない。  pyfltr: allow-comment"""
    directory = _area(tmp_path)
    asked = tmp_path / "asked"
    process = _spawn(
        "import pathlib, signal, time;"
        f" signal.signal(signal.SIGTERM, lambda *_: pathlib.Path({str(asked)!r}).touch());"
        " print('ready', flush=True)\nwhile True: time.sleep(0.1)"
    )
    try:
        instance = _instance(process.pid)
        registry = GenerationRegistry(directory)
        registry.reserve("current", directory, "1.0.0")
        identity = service_transport.process_identity(process.pid)
        registry.publish("current", endpoint="unused", process=identity, server_instance=instance)
        _record(tmp_path, monkeypatch, instance, session_registry.PublicationState.PENDING_RUNNING)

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

    registry = GenerationRegistry(tmp_path)
    assert registry.forget_exited() == 1
    assert registry.forget_exited() == 0

    assert registry.generations() == {name: {**entry} for name, entry in generations.items()}
    assert not (tmp_path / "killed.json").exists() and not (tmp_path / "killed.load.json").exists()
    assert (tmp_path / "killed.stderr.log").exists()


def test_forgotten_generation_is_not_reserved_again_from_its_retained_copy(tmp_path: pathlib.Path) -> None:
    """同じ版の旧世代が退役を記録せず終了しても、片付けの後に旧内容から受付先へ戻らない。  pyfltr: allow-comment"""
    alive = service_transport.process_identity(os.getpid())
    generations = {
        "old": {"epoch": 1, "ready": True, "process": _DEAD, "version": "1"},
        "new": {"epoch": 2, "ready": True, "process": alive, "version": "1"},
    }
    for name, entry in generations.items():
        entry.update(generation=name, root=str(tmp_path), endpoint="unused")
    with agents_generation_index.locked_index(tmp_path) as data:
        data.update(current="new", next_epoch=3, generations=generations)
    (tmp_path / "old.json").write_text(json.dumps({"process": _DEAD}), encoding="utf-8")
    registry = GenerationRegistry(tmp_path)

    assert registry.forget_exited() == 1

    assert registry.reserve("old", tmp_path, "1")["generation"] == "new"


def test_old_version_without_retire_request_reports_reason_without_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    """終了要求の内部操作を持たない旧版には、要求の段ではシグナルを送らず、外からの判定へ理由を渡す。  pyfltr: allow-comment"""

    def unsupported(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("未対応の操作: request_retire")

    signals: list[tuple[int, int]] = []
    monkeypatch.setattr(service_rpc, "request_sync", unsupported)
    monkeypatch.setattr(os, "kill", lambda pid, signum: signals.append((pid, signum)))

    reason = service_prune._request_shutdown({"generation": "G", "process": "4242:1", "endpoint": "unused"})  # noqa: SLF001

    assert isinstance(reason, str) and "旧版" in reason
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
    # pyfltr: allow-comment 試験の子は、終了を直ちに回収しないとゾンビが生存と判定される（実際の世代は子ではない）。
    threading.Thread(target=process.wait, daemon=True).start()
    return process


def _old_generation(directory: pathlib.Path, process: subprocess.Popen[str]) -> tuple[str, str]:
    """応答しない（旧版や接続できない）受付先でない旧世代と、生きている現行の受付を世代索引へ置く。  pyfltr: allow-comment"""
    identity = service_transport.process_identity(process.pid)
    instance = _instance(process.pid)
    registry = GenerationRegistry(directory)
    registry.reserve("old", directory, "1.0.0")
    registry.publish("old", endpoint="\0agent-toolkit-prune-test-unreachable", process=identity, server_instance=instance)
    registry.reserve("current", directory, "1.0.1")
    registry.publish("current", endpoint="unused", process=service_transport.process_identity(os.getpid()))
    return identity, instance


def _record(
    state_root: pathlib.Path, monkeypatch: pytest.MonkeyPatch, instance: str, state: session_registry.PublicationState
) -> str:
    """その世代を所有者とする登録簿の記録を、管理サービスと同じ`session_registry.publish`で書く。  pyfltr: allow-comment"""
    session_id = "prune-test-session"
    monkeypatch.setattr(session_registry, "_OWNER_SERVER_INSTANCE", instance)
    session_registry.publish(session_id, state=state, turn_seq=1, state_root=state_root)
    monkeypatch.setattr(session_registry, "_OWNER_SERVER_INSTANCE", None)
    return session_id


def _area(tmp_path: pathlib.Path) -> pathlib.Path:
    directory = tmp_path / "services" / "agents-server"
    directory.mkdir(parents=True)
    return directory


@pytest.mark.timeout(60)
@pytest.mark.skipif(
    os.name == "nt", reason="実プロセスへのシグナルと接続の観測をLinuxで確かめる。Windowsの停止はCIで別に確かめる"
)
def test_unused_old_generation_that_ignores_termination_is_stopped(tmp_path: pathlib.Path) -> None:
    """終了要求に応じず、SIGTERMも受け付けない未使用の旧世代を、SIGKILLで止めて件数を返す。  pyfltr: allow-comment

    2026-12-21のcirceで、12-06〜12-15に起動した旧版11個（約5.6GiB）が更新後も残り、手でSIGKILLするまで終わらなかった。
    """
    directory = _area(tmp_path)
    process = _spawn(_IGNORE_TERM)
    try:
        _old_generation(directory, process)

        report = service_prune.prune(directory, wait_seconds=0.0, signal_wait_seconds=2.0, candidates=[])

        assert process.wait() == -9
        assert report.stopped == report.forced == [f"1.0.0（pid {process.pid}）"]
        assert not report.kept
        assert "終了1件（うち強制終了1件）" in (report.summary() or "")
        current = GenerationRegistry(directory).current()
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
            _IGNORE_TERM, session_registry.PublicationState.PENDING_RUNNING, "実行中か自動再開を待つ担当", id="running"
        ),
        # pyfltr: allow-comment 自動再開の待ちは、結果を出さないまま終わったturn（completedで`terminal`が偽）として公開される。
        pytest.param(
            _IGNORE_TERM, session_registry.PublicationState.PENDING_COMPLETED, "実行中か自動再開を待つ担当", id="auto-resume"
        ),
        pytest.param(
            _IGNORE_TERM, session_registry.PublicationState.RESULT_COMPLETED, "ファイルに公開していない結果", id="result"
        ),
        pytest.param(_WITH_CHILD, None, "子プロセス1件", id="child"),
    ],
)
def test_old_generation_in_use_is_kept(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    code: str,
    state: session_registry.PublicationState | None,
    reason: str,
) -> None:
    """実行中・自動再開の待ちの担当、ファイルにない結果、子プロセスを持つ旧世代は止めない。  pyfltr: allow-comment"""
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
        assert not GenerationRegistry(directory).generations()["old"].get("retired")
    finally:
        for child in psutil.Process(process.pid).children(recursive=True):
            child.kill()
        process.kill()
        process.wait()


@pytest.mark.timeout(60)
@pytest.mark.skipif(os.name == "nt", reason="実プロセスへのシグナルをLinuxで確かめる")
@pytest.mark.parametrize("reason", ["stopped", "retention_expired"])
def test_old_generation_with_only_released_records_is_stopped(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, reason: session_registry.ReleaseReason
) -> None:
    """管理サービスと同じ`session_registry.release`が書いた解放済みの記録だけを持つ旧世代を止める。  pyfltr: allow-comment

    2026-12-22のcirceで、解放済みの記録を実行中の担当と読み、未使用の旧世代3つを更新9回の全てで残した。
    """
    directory = _area(tmp_path)
    process = _spawn(_IGNORE_TERM)
    try:
        _identity, instance = _old_generation(directory, process)
        session_id = _record(tmp_path, monkeypatch, instance, session_registry.PublicationState.RESULT_COMPLETED)
        assert session_registry.release(session_id, reason=reason, state_root=tmp_path)
        assert session_registry.resolve(session_id, state_root=tmp_path).server_instance == instance

        report = service_prune.prune(directory, wait_seconds=0.0, signal_wait_seconds=2.0, candidates=[])

        assert not report.kept
        assert report.forced == [f"1.0.0（pid {process.pid}）"]
        assert process.wait() == -9
    finally:
        process.kill()
        process.wait()


def _change_result(result: pathlib.Path, change: str) -> None:
    """`publish_result`で公開した結果（turn 1）の原本を、印を残したまま変える。  pyfltr: allow-comment"""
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
    """ファイルへ公開した結果だけを持つ旧世代は止め、未取り出しの結果は停止後もファイルから読める。  pyfltr: allow-comment

    公開の印があり原本を回収済みの結果と、通常名の原本が終了識別の揃った別のturnの結果も、残す理由にしない。
    """
    directory = _area(tmp_path)
    process = _spawn(_IGNORE_TERM)
    try:
        _identity, instance = _old_generation(directory, process)
        session_id = _record(tmp_path, monkeypatch, instance, session_registry.PublicationState.RESULT_COMPLETED)
        result = session_layout.results_directory("root-session", tmp_path) / f"{session_id}.json"
        result.parent.mkdir(parents=True)
        retained_results.publish_result(
            result, {"status": "completed", "turn_seq": 1, "finalized_at": "t", "agent_message": "済"}
        )
        if change != "readable":
            _change_result(result, change)

        report = service_prune.prune(directory, wait_seconds=0.0, signal_wait_seconds=2.0, candidates=[])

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
    registry = GenerationRegistry(directory)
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
    """生存するサービス本体がなく、起動の途中でもない隔離領域は、片付けでディレクトリごと消える。  pyfltr: allow-comment

    2026-12-21の作業ホストで隔離領域が468件残り、世代の記録にある配布元の多くは既に存在しなかった。
    """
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
    """生存の印・稼働中の記録・直近の予約・起動ロックの保持がある隔離領域は消さない。  pyfltr: allow-comment"""
    base, directory = _isolated(tmp_path)
    with service_alive.hold(directory, "4242:1"):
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
    """削除と重なってロックを待っていた側は、作り直した領域でロックを取り直し、索引を書く。  pyfltr: allow-comment"""
    _base, directory = _isolated(tmp_path)
    original = file_lock.acquire_lock
    removed = []

    def acquire(handle: Any, **kwargs: Any) -> None:
        if not removed:
            # pyfltr: allow-comment ロックを開いた後、取る前に領域が削除された順序を作る。
            removed.append("removing")
            removed[0] = service_prune.remove_unused(directory, [])
        original(handle, **kwargs)

    monkeypatch.setattr(file_lock, "acquire_lock", acquire)
    registry = GenerationRegistry(directory)
    entry = registry.reserve("new", tmp_path, "2.0.0")

    assert removed == [None]
    assert entry["epoch"] == 1
    assert GenerationRegistry(directory).generations()["new"]["epoch"] == 1


def _registry_file(state_root: pathlib.Path, name: str) -> pathlib.Path:
    directory = session_registry.registry_directory(state_root)
    directory.mkdir(parents=True, exist_ok=True)
    return directory / name


@pytest.mark.timeout(60)
@pytest.mark.skipif(os.name == "nt", reason="実プロセスへのシグナルと読取拒否のアクセス権をLinuxで確かめる")
@pytest.mark.parametrize(
    "damage", ["broken", "denied", "broken-plain", "plain-missing-end", "dedicated-missing-end", "dedicated-mismatch"]
)
def test_unverifiable_registry_or_result_keeps_old_generation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    """登録簿の記録が壊れているか読めない時と、公開後に結果の原本だけが壊れた時は、旧世代を止めない。  pyfltr: allow-comment

    どちらも未使用を確かめられない。
    原本の破損には、通常名と終了別の原本の終了識別の欠落と、終了別の原本の識別が印と違う場合を含む。
    登録簿の索引は読めない記録を所有の起動単位なしとし、どの世代の担当か分からないため、残す理由にする。
    """
    if damage == "denied" and os.geteuid() == 0:
        pytest.skip("rootはアクセス権に関係なく読める")
    directory = _area(tmp_path)
    process = _spawn(_IGNORE_TERM)
    try:
        _identity, instance = _old_generation(directory, process)
        if damage == "broken":
            _registry_file(tmp_path, "broken.json").write_text("{", encoding="utf-8")
            expected = "登録簿の記録を読めない（broken）"
        elif damage == "denied":
            session_id = _record(tmp_path, monkeypatch, instance, session_registry.PublicationState.PENDING_RUNNING)
            _registry_file(tmp_path, f"{session_id}.json").chmod(0)
            expected = f"登録簿の記録を読めない（{session_id}）"
        else:
            session_id = _record(tmp_path, monkeypatch, instance, session_registry.PublicationState.RESULT_COMPLETED)
            result = session_layout.results_directory("root-session", tmp_path) / f"{session_id}.json"
            result.parent.mkdir(parents=True)
            retained_results.publish_result(
                result, {"status": "completed", "turn_seq": 1, "finalized_at": "t", "agent_message": "済"}
            )
            _change_result(result, damage)
            expected = f"ファイルの結果を読めない（{session_id}）"

        report = service_prune.prune(directory, wait_seconds=0.0, signal_wait_seconds=1.0, candidates=[])

        assert process.poll() is None
        assert not report.stopped
        assert report.kept == [(f"1.0.0（pid {process.pid}）", expected)]
        assert not GenerationRegistry(directory).generations()["old"].get("retired")
    finally:
        for path in session_registry.registry_directory(tmp_path).glob("*.json"):
            path.chmod(0o600)
        process.kill()
        process.wait()


def _in_use_target(name: str) -> str:
    """SIGTERMを無視し、抽象名前空間のunixソケットで接続を受け付け、SIGUSR1で子プロセスを作る旧世代。  pyfltr: allow-comment"""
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
    """初回の判定の後かSIGTERMの後に、実行中の記録・接続・子プロセスが現れたら、次のシグナルを送らない。  pyfltr: allow-comment

    使用の判定は初回・SIGTERMの直前・SIGKILLの直前に行う。現れる時点を、送る直前の判定の直前に置く。
    """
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
                    _record(tmp_path, monkeypatch, instance, session_registry.PublicationState.PENDING_RUNNING)
                elif use == "connection":
                    import socket

                    client = socket.socket(socket.AF_UNIX)
                    client.connect("\0" + name)
                    assert client.recv(1) == b"x"
                    clients.append(client)
                else:
                    os.kill(process.pid, signal.SIGUSR1)
                    deadline = time.monotonic() + 10
                    while not psutil.Process(process.pid).children() and time.monotonic() < deadline:
                        time.sleep(0.05)
            return original(*args)

        monkeypatch.setattr(service_prune, "_hold_reason", hold_reason)

        report = service_prune.prune(directory, wait_seconds=0.0, signal_wait_seconds=1.0, candidates=[])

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


_RECORD_TERM = (
    "import signal, sys, time\n"
    "signal.signal(signal.SIGTERM, lambda *_: open(sys.argv[1], 'w').close())\n"
    "print('ready', flush=True)\n"
    "while True: time.sleep(1)\n"
)


@pytest.mark.timeout(60)
@pytest.mark.skipif(os.name == "nt", reason="実プロセスへのシグナルをLinuxで確かめる")
@pytest.mark.parametrize("reused", ["before-check", "after-check"])
def test_reused_pid_receives_no_signal(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, reused: str) -> None:
    """照合の前後でPIDが別のプロセスに再利用されたら、シグナルを送らず、受付も変えない。  pyfltr: allow-comment

    - before-check: 初回の判定の後、シグナルの前の照合で、PIDの起動時刻が別のプロセスを示す。
    - after-check: 照合の後、送る直前にPIDが別のプロセスへ移る。psutilが送る直前に対象の起動時刻を照らす。
    PIDの再利用は起こせないため、前者は起動時刻の読み取り、後者はpsutilの対象が記録した起動時刻を変えて模擬する。
    """
    directory = _area(tmp_path)
    marker = tmp_path / "terminated"
    process = _spawn_with(_RECORD_TERM, str(marker))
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

        report = service_prune.prune(directory, wait_seconds=0.0, signal_wait_seconds=1.0, candidates=[])

        time.sleep(0.2)
        assert process.poll() is None and not marker.exists()
        assert not report.forced
        current = GenerationRegistry(directory).current()
        assert current is not None and current["generation"] == "current" and not current.get("retired")
        assert GenerationRegistry(directory).generations()["old"]["process"] == identity
    finally:
        process.kill()
        process.wait()
