from __future__ import annotations

import contextlib
import json
import pathlib
import subprocess
import sys
import time
from unittest import mock

import psutil
import pytest

from agent_toolkit._common import process_identity, process_scan, process_tree, service_processes
from agent_toolkit._testing import helpers, late_descendant, service_lifetime

_WORKER = """
import contextlib,dataclasses,json,os,pathlib,subprocess,sys,time
import psutil
from agent_toolkit._common import process_identity,process_tree
from agent_toolkit._testing import helpers,service_lifetime
base, marker, outcome, child, namespace = sys.argv[1:]
path = pathlib.Path(marker)
guard = contextlib.nullcontext() if outcome == "interrupted-outer" else service_lifetime.guard(pathlib.Path(base))
with guard, process_tree.ProcessIdentityPins() as pins:
    launchers = [
        subprocess.Popen([
            sys.executable, "-c", child, str(path.with_suffix(f".service-{index}")),
            *args, "agent_toolkit/_agents_server/service.py", namespace, "test-generation",
        ])
        for index, args in enumerate((["--agents-service"], []))
    ]
    draft = path.with_suffix(".tmp")
    owned = []
    deadline = time.monotonic() + 20
    for index, launcher in enumerate(launchers):
        root = psutil.Process(launcher.pid)
        assert pins.retain(root), "起動元の親世代を保持できない"
        owned.append(dataclasses.asdict(process_identity.ProcessIdentity.capture(root)))
        service = path.with_suffix(f".service-{index}")
        while (published := helpers.read_published(service)) is None:
            assert launcher.poll() is None and time.monotonic() < deadline, "サービス本体が起動しない"
            time.sleep(0.02)
        owned.append(json.loads(published))
    draft.write_text(json.dumps({
        "worker": dataclasses.asdict(process_identity.ProcessIdentity.capture(psutil.Process(os.getpid()))),
        "services": owned,
    }))
    draft.replace(path)
    if outcome.startswith("interrupted"):
        sys.stdin.buffer.read()
        path.with_suffix(".normal-exit").touch()
    else:
        assert sys.stdin.buffer.read(1) == b"1"
    if outcome == "failure":
        raise SystemExit(3)
"""

_REPORT_SERVICE = """
import dataclasses,json,os,pathlib,sys
import psutil
from agent_toolkit._common import process_identity
marker = pathlib.Path(sys.argv[1])
draft = marker.with_suffix(marker.suffix + ".tmp")
identity = process_identity.ProcessIdentity.capture(psutil.Process(os.getpid()))
draft.write_text(json.dumps(dataclasses.asdict(identity)), encoding="utf-8")
draft.replace(marker)
"""


def _namespace(state_base: pathlib.Path, name: str) -> str:
    return str(state_base / "agent-toolkit" / "services" / name)


@pytest.mark.parametrize("outcome", ["success", "failure", "interrupted", "interrupted-outer"])
@pytest.mark.parametrize("name", ["agents-server", "agents-server-elevated-isolated-" + "a" * 64])
def test_guard_reclaims_only_the_workers_service(tmp_path: pathlib.Path, outcome: str, name: str) -> None:
    owned = tmp_path / "owned"
    marker = tmp_path / "identities.json"
    service = "agent_toolkit/_agents_server/service.py"
    child = _REPORT_SERVICE + late_descendant.held_source(tmp_path / "release")
    with (
        late_descendant.held_process(tmp_path, service, _namespace(tmp_path / "other", name), "generation") as other,
        process_tree.ProcessIdentityPins() as pins,
        process_tree.process_scope(
            [sys.executable, "-c", _WORKER, str(owned), str(marker), outcome, child, _namespace(owned, name)],
            stdin=subprocess.PIPE,
        ) as worker,
        contextlib.ExitStack() as cleanup,
    ):
        cleanup.enter_context(service_lifetime.guard(owned))
        deadline = time.monotonic() + 20
        while (published := helpers.read_published(marker)) is None:
            assert worker.poll() is None and time.monotonic() < deadline, "所有プロセスを取得できない"
            time.sleep(0.02)
        record = json.loads(published)
        actual_worker = process_identity.ProcessIdentity.parse(record["worker"])
        identities = [process_identity.ProcessIdentity.parse(item) for item in record["services"]]
        root = psutil.Process(worker.pid)
        launched = [root, *process_scan.descendants_of(root)]
        process = _retain_launched(actual_worker, launched, pins)
        for identity in identities:
            _retain_launched(identity, launched, pins)
        assert all(_running(identity) for identity in identities)
        interrupted = outcome.startswith("interrupted")
        if interrupted:
            assert process.is_running()
            process.kill()
        else:
            assert worker.stdin is not None
            worker.stdin.write(b"1")
            worker.stdin.flush()
        status = worker.wait(timeout=45)
        if interrupted:
            assert not _running(actual_worker)
            assert not marker.with_suffix(".normal-exit").exists()
        else:
            assert status == (3 if outcome == "failure" else 0)
        if outcome == "interrupted-outer":
            assert all(_running(identity) for identity in identities), "外側の回収が始まる前に所有プロセスが終了した"
        else:
            while any(_running(identity) for identity in identities):
                assert time.monotonic() < deadline + 45, "内側の回収で管理プロセスが残る"
                time.sleep(0.02)
        cleanup.close()
        assert not any(_running(identity) for identity in identities), "外側の回収後も管理プロセスが残る"
        assert other.poll() is None


def _retain_launched(
    identity: process_identity.ProcessIdentity, launched: list[psutil.Process], pins: process_tree.ProcessIdentityPins
) -> psutil.Process:
    for process in launched:
        if identity.matches(process):
            assert pins.retain(process), "起動した世代を保持できない"
            return process
    raise AssertionError(f"起動した世代の一覧にない: {identity}")


def _running(identity: process_identity.ProcessIdentity) -> bool:
    try:
        process = psutil.Process(identity.pid)
        return identity.matches(process) and process.status() not in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}
    except psutil.NoSuchProcess:
        return False


@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("retained", [False, True])
def test_recover_holds_one_generation_before_any_stop(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, changed: bool, retained: bool
) -> None:
    wrapper = mock.Mock(spec=psutil.Process, pid=10)
    wrapper.create_time.return_value = 2.0
    child = mock.Mock(spec=psutil.Process, pid=11)
    child.create_time.return_value = 3.0
    targets = [
        (1, wrapper, process_identity.ProcessIdentity(10, 1.0 if changed else 2.0)),
        (1, child, process_identity.ProcessIdentity(11, 3.0)),
    ]
    held = []
    stops = []

    def retain(process: psutil.Process) -> bool:
        held.append(process)
        return process is not child or retained

    def stop(
        root: psutil.Process | None,
        *,
        known: tuple[psutil.Process, ...] | list[psutil.Process] = (),
        pins: process_tree.ProcessIdentityPins | None = None,
    ) -> process_tree.TreeStopResult:
        stops.append((root, list(known), pins, list(held)))
        targets.clear()
        return process_tree.TreeStopResult(list(known), [], [])

    entered = mock.MagicMock(spec=process_tree.ProcessIdentityPins)
    entered.__enter__.return_value = entered
    entered.retain.side_effect = retain
    monkeypatch.setattr(process_tree, "ProcessIdentityPins", lambda: entered)
    stop_tree = mock.Mock(side_effect=stop)
    monkeypatch.setattr(process_tree, "stop_tree", stop_tree)
    monkeypatch.setattr(service_processes, "targets", lambda _state: targets)
    if not retained:
        with pytest.raises(RuntimeError, match="世代を保持できない"):
            service_processes.stop(tmp_path)
        stop_tree.assert_not_called()
    else:
        service_processes.stop(tmp_path)
        expected = [child] if changed else [wrapper, child]
        assert stops == [(None, expected, entered, expected)]


def test_recover_exits_after_single_scan_when_no_targets_remain(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    def scan(_state: pathlib.Path) -> list[tuple[int, psutil.Process, process_identity.ProcessIdentity]]:
        nonlocal calls
        calls += 1
        return []

    monkeypatch.setattr(service_processes, "targets", scan)
    service_processes.stop(tmp_path)
    assert calls == 1
