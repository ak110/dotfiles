"""生存中の旧世代が登録の書き手として残る終了済みsessionを、現世代の`stop`で破棄できることを確かめる。  pyfltr: allow-comment"""

import asyncio
import contextlib
import json
import os
import pathlib
import subprocess
import sys
import time
from collections.abc import Generator
from typing import Any

import pytest

from agent_toolkit._agents_server import service_rpc
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._agents_server.service_publication_test import (
    _OWNED,
    _PARENT,
    _SESSION,
    _isolated_directory,
    _launch_generation_process,
    _launch_previous_generation,
    _start_generation,
    _wait_for_child_file,
    _wait_for_discovery,
)
from agent_toolkit._common import registry_forwarding, session_registry, session_release

pytestmark = [pytest.mark.timeout(30)]

_TERMINAL, _RUNNING = "01a253f2-c354-75e2-a11e-660a8a75623f", "f95607a6-e4c4-48ab-8f96-ee84895c07b2"


@contextlib.contextmanager
def _held_process() -> Generator[session_registry.ProcessIdentity]:
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as process:
        try:
            identity = session_registry.ProcessIdentity.of(process.pid)
            assert identity is not None
            yield identity
        finally:
            process.kill()
            process.wait()


async def _launch_old_generation(
    directory: pathlib.Path, tmp_path: pathlib.Path, registry: GenerationRegistry, children: list[subprocess.Popen]
) -> dict[str, Any]:
    script = tmp_path / "old.py"
    script.write_text(
        "import asyncio, pathlib, sys\n"
        "from agent_toolkit._agents_server import service\n"
        "service.ServiceCoordinator.can_retire = lambda self: False\n"
        "pathlib.Path(__file__).with_suffix('.ready').touch()\n"
        "asyncio.run(service.run(pathlib.Path(sys.argv[1]), 'old'))\n",
        encoding="utf-8",
    )
    registry.reserve("old", tmp_path / "old", "1.0.0")
    process = await _launch_generation_process(script, [str(directory)], tmp_path, children)
    target = await _wait_for_discovery(directory, "old", process)
    registry.publish("old", endpoint=target["endpoint"], process=target["process"], server_instance=target["server_instance"])
    return target


def _publish_owned_by(
    old: dict[str, Any], owner: session_registry.ProcessIdentity, session_id: str, status: str, executor, state_root
) -> None:
    identity = registry_forwarding.PublicationIdentity(owner, old["server_instance"], None)
    with registry_forwarding.bind(None, owner=identity):
        session_registry.publish(
            session_id,
            state=session_registry.PublicationState.from_status(status, result_available=status != "running"),
            engine="codex",
            cwd=str(state_root),
            turn_seq=1,
            processes=(owner, executor),
            owner_root_session_id=_PARENT,
            state_root=state_root,
        )


@pytest.mark.usefixtures("recovered_previous_generations")
@pytest.mark.asyncio
async def test_stop_releases_terminal_session_recorded_by_live_previous_generation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """実行中のsessionを抱えて生きる旧世代が記録を持つ終了済みsessionを、現世代の`stop`で破棄できる。  pyfltr: allow-comment

    2026-12-08、旧世代の会話を新世代へ移した後も登録簿の書き手が旧世代のまま残り、`stop`が
    「recorded by processes still alive outside this agents_server」で拒否されて、最終化済みのレーンを削除できなかった。
    実行中のsessionの`stop`は従来どおり拒否する。
    """
    directory = _isolated_directory(tmp_path, monkeypatch)
    state_root = directory.parent.parent
    registry = GenerationRegistry(directory)
    children: list[subprocess.Popen] = []
    stop = asyncio.Event()
    serving = None
    caller = {"environment": {**os.environ, "CODEX_THREAD_ID": _PARENT}, "cwd": str(tmp_path), "connection_id": "stop"}

    async def call(target: dict[str, Any], session_id: str) -> dict:
        return await service_rpc.request(
            target, "public_call", {"caller": caller, "params": {"name": "stop", "arguments": {"session_id": session_id}}}
        )

    with _held_process() as executor:
        try:
            old = await _launch_old_generation(directory, tmp_path, registry, children)
            old_owner = session_registry.ProcessIdentity.of(children[0].pid)
            assert old_owner is not None
            exited = session_registry.ProcessIdentity(os.getpid() + 1_000_000, 0.0)
            _publish_owned_by(old, old_owner, _TERMINAL, "failed", exited, state_root)
            _publish_owned_by(old, old_owner, _RUNNING, "running", executor, state_root)
            _publish_owned_by(old, old_owner, _SESSION, "running", exited, state_root)
            await asyncio.sleep(1.05)
            registry.reserve("new", tmp_path / "new", "1.0.1")
            serving, new = await _start_generation(directory, "new", stop)
            assert (await service_rpc.request(new, "publish", {}))["generation"] == "new"

            running_record = session_registry.registry_directory(state_root) / f"{_RUNNING}.json"
            original = running_record.read_bytes()
            running = await call(new, _RUNNING)
            assert running.get("isError") and f"error.recovery=owner_lost: {_RUNNING}" in str(running), running
            assert running_record.read_bytes() == original

            idle = await call(new, _SESSION)
            assert not idle.get("isError"), idle
            released = session_registry.resolve(_SESSION, state_root=state_root)
            assert released.state is session_registry.Resolution.RELEASED
            assert released.resume_info is not None and released.resume_info.status == "interrupted"

            stopped = await call(new, _TERMINAL)
            assert not stopped.get("isError"), stopped
            record = json.loads((session_registry.registry_directory(state_root) / f"{_TERMINAL}.json").read_text("utf-8"))
            # pyfltr: allow-comment 解放したのは記録の書き手の旧世代だけで、現世代は同じ記録を書き直していない。
            assert record["released_reason"] == "stopped" and record["server_instance"] == old["server_instance"], record
            assert children[0].poll() is None
            repeated = await call(new, _TERMINAL)
            assert not repeated.get("isError"), repeated
            # pyfltr: allow-comment `atk lane delete`が各sessionに行う解放の照合も、保持の理由を返さない。
            assert (
                session_release.request_release(_TERMINAL, tmp_path, deadline=time.monotonic(), state_root=state_root) is None
            )
        finally:
            stop.set()
            if serving is not None:
                await asyncio.gather(serving, return_exceptions=True)
            for process in children:
                process.kill()
                process.wait()


@pytest.mark.usefixtures("recovered_previous_generations")
@pytest.mark.asyncio
async def test_release_request_of_lane_delete_is_answered_by_live_previous_generation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """どの会話も保持しない終了済みsessionの解放要求に、記録の書き手の旧世代が応答して登録を解放する。  pyfltr: allow-comment

    修正前は旧世代が応答せず、`atk lane delete`は期限まで待って保持の理由を返した。
    """
    directory = _isolated_directory(tmp_path, monkeypatch)
    state_root = directory.parent.parent
    registry = GenerationRegistry(directory)
    children: list[subprocess.Popen] = []
    try:
        old = await _launch_old_generation(directory, tmp_path, registry, children)
        old_owner = session_registry.ProcessIdentity.of(children[0].pid)
        assert old_owner is not None
        exited = session_registry.ProcessIdentity(os.getpid() + 1_000_000, 0.0)
        _publish_owned_by(old, old_owner, _TERMINAL, "failed", exited, state_root)
        reason = await asyncio.to_thread(
            session_release.request_release, _TERMINAL, tmp_path, deadline=time.monotonic() + 10, state_root=state_root
        )
        assert reason is None
        assert session_registry.resolve(_TERMINAL, state_root=state_root).state is session_registry.Resolution.RELEASED
        assert children[0].poll() is None
    finally:
        for process in children:
            process.kill()
            process.wait()


@pytest.mark.skipif(os.name == "nt", reason="旧世代の子プロセスの会話を使う試験はPOSIXの公開試験と同じ範囲で確かめる")
@pytest.mark.usefixtures("recovered_previous_generations")
@pytest.mark.asyncio
async def test_previous_generation_releases_terminal_session_held_by_its_conversation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧世代の会話が持つsessionは、終了するまで解放を断り、終了後はその会話の`stop`で破棄する。  pyfltr: allow-comment"""
    directory = _isolated_directory(tmp_path, monkeypatch)
    registry = GenerationRegistry(directory)
    processes: list[subprocess.Popen] = []
    stop = asyncio.Event()
    serving = None
    try:
        old = await _launch_previous_generation(tmp_path, directory, "IN_PROGRESS", processes, mode="stop_recovery")
        registry.reserve("new", tmp_path / "new", "1.0.1")
        serving, new = await _start_generation(directory, "new", stop)
        assert (await service_rpc.request(new, "publish", {}))["generation"] == "new"
        released = tmp_path / "released-session"
        assert await service_rpc.request(old, "release_terminal", {"session_id": _SESSION}) == {"released": False}
        assert not released.exists()
        (tmp_path / "finish-turn").touch()
        await _wait_for_child_file(tmp_path / "terminal-result", processes[0])
        assert await service_rpc.request(old, "release_terminal", {"session_id": _SESSION}) == {"released": True}
        assert released.read_text(encoding="utf-8").splitlines() == [_SESSION]
        assert await service_rpc.request(old, "owns", {**_OWNED, "session_id": "other-child"})
    finally:
        stop.set()
        if serving is not None:
            await asyncio.gather(serving, return_exceptions=True)
        for process in processes:
            process.kill()
            process.wait()
