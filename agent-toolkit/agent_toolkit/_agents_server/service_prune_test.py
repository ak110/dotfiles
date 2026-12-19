import json
import os
import pathlib
import subprocess
import sys
from typing import Any

import pytest

from agent_toolkit._agents_server import (
    service_prune,
    service_rpc,
    service_shutdown_order_test,
    service_transport,
    service_types,
)
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import agents_generation_index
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
    """記録から外れ、アイドル終了も遠い起動は、会話を持つ間は理由とともに残り、会話が終わると終了する。  pyfltr: allow-comment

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
                assert len(report.kept) == 1
                assert report.kept[0][1] == "保持: MCP接続1件。保持が終わると自分で終了する"
                assert processes[0].poll() is None
            # 最初の要求で予約された退役が、接続の終了後に完了する。  pyfltr: allow-comment
            assert processes[0].wait() == 0
    finally:
        overwriter.kill()
        overwriter.wait()


def service_forward_start(caller: Any, source: pathlib.Path) -> service_types.GenerationTarget:
    from agent_toolkit._agents_server import service_forward

    return service_forward.ensure_service(caller, source)


@pytest.mark.timeout(30)
def test_current_generation_refuses_retire_request(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_root, _environment, caller, directory = service_shutdown_order_test._idle_caller(tmp_path, isolated=True)  # noqa: SLF001
    source, _retained, processes = service_shutdown_order_test._launchable_source(  # noqa: SLF001
        tmp_path, monkeypatch, setup="service._IDLE_SECONDS = 3600.0"
    )
    with service_lifetime.guard(state_root):
        owner = service_forward_start(caller, source)
        assert service_rpc.request_sync(owner, "request_retire", {}, timeout=5) == {
            "accepted": False,
            "held": ["現在の受付先"],
        }
        assert service_prune.prune(directory, wait_seconds=0.5).summary() is None
        with pytest.raises(subprocess.TimeoutExpired):
            processes[0].wait(timeout=1.0)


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


def test_old_version_without_retire_request_is_kept_without_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    """終了要求の内部操作を持たない旧版にはシグナルを送らず、理由を返して残す。  pyfltr: allow-comment

    旧版のシグナル処理は受付先かどうかを確かめないため、障害復旧で受付先へ戻った世代も止め得る。
    """

    def unsupported(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("未対応の操作: request_retire")

    signals: list[tuple[int, int]] = []
    monkeypatch.setattr(service_rpc, "request_sync", unsupported)
    monkeypatch.setattr(os, "kill", lambda pid, signum: signals.append((pid, signum)))

    reason = service_prune._request_shutdown({"generation": "G", "process": "4242:1", "endpoint": "unused"})  # noqa: SLF001

    assert isinstance(reason, str) and "旧版" in reason
    assert not signals
