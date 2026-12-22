from __future__ import annotations

import asyncio
import json
import pathlib
import shutil
import sqlite3
from typing import Any
from unittest.mock import Mock

import pytest

from agent_toolkit._agents_server import allocation_review, service_forward, service_rpc, service_transport
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._agents_server.service_start_requests import StartRequests
from agent_toolkit._common import (
    claude_quota_guard,
    runtime_environment,
    service_alive,
    service_distribution,
    storage_locations,
    usage_observation,
)

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


def _make_distribution(
    base: pathlib.Path,
    name: str,
    *,
    version: str,
    marker_code: str,
    source_origin: pathlib.Path | None = None,
) -> pathlib.Path:
    if source_origin is not None:
        wrapper = base / f"{name}-copy"
        wrapper.mkdir(parents=True, exist_ok=True)
        root = wrapper / name
        (wrapper / ".agent-toolkit-plugin-root.json").write_text(
            json.dumps({"source": str(source_origin.resolve()), "root_name": name}),
            encoding="utf-8",
        )
    else:
        root = base / name
    (root / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"version": version}), encoding="utf-8")
    (root / "agent_toolkit").mkdir(parents=True, exist_ok=True)
    (root / "agent_toolkit" / "marker.py").write_text(f"VALUE = {marker_code!r}\n", encoding="utf-8")
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    (root / "scripts" / "launch.py.lock").write_text("", encoding="utf-8")
    return root


class _FakeProcess:
    def __init__(self, pid: int) -> None:
        self.pid = pid

    def poll(self) -> int | None:
        return None

    def wait(self, timeout: float | None = None) -> int:
        return 0


class _FakePeer:
    def __init__(self, generation: str) -> None:
        self.generation = generation

    def __enter__(self) -> _FakePeer:
        return self

    def __exit__(self, *_args: object) -> None:
        pass

    def poll(self, _timeout: float) -> bool:
        return True


def _install_fake_service(
    monkeypatch: pytest.MonkeyPatch, registry: GenerationRegistry, *, start_pid: int = 1000
) -> tuple[set[str], list[pathlib.Path]]:
    alive_processes: set[str] = set()
    launched_roots: list[pathlib.Path] = []
    next_pid = start_pid

    def fake_launch(
        command: list[str], _attempts: list[dict[str, Any]], *, stderr: Any, cwd: pathlib.Path, env: dict[str, str]
    ) -> _FakeProcess:
        nonlocal next_pid
        next_pid += 1
        pid = next_pid
        process_id = f"{pid}:fake"
        generation = command[-1]
        launched_roots.append(cwd.resolve())
        alive_processes.add(process_id)
        registry.write_ready(
            {
                "generation": generation,
                "endpoint": f"fake://{generation}/{pid}",
                "process": process_id,
                "root": str(cwd.resolve()),
            }
        )
        return _FakeProcess(pid)

    def fake_rpc(target: dict[str, Any], operation: str, _arguments: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        if operation == "publish":
            registry.publish(target["generation"], endpoint=target["endpoint"], process=target["process"])
            return target
        if operation == "ping":
            return {"generation": target["generation"]}
        raise AssertionError(f"unexpected rpc: {operation}")

    monkeypatch.setattr(service_forward, "_launch_service", fake_launch)
    monkeypatch.setattr(service_transport, "process_visible", lambda process: process in alive_processes)
    monkeypatch.setattr(service_transport, "other_network_namespace", lambda _process: False)
    monkeypatch.setattr(service_alive, "held", lambda process: process in alive_processes)
    monkeypatch.setattr(
        service_transport,
        "connect",
        lambda endpoint, _p: _FakePeer(endpoint.removeprefix("fake://").split("/", 1)[0]),
    )
    monkeypatch.setattr(service_transport, "send", lambda _peer, _payload: None)
    monkeypatch.setattr(service_transport, "receive", lambda peer: {"result": {"generation": peer.generation}})
    monkeypatch.setattr(service_rpc, "request_sync", fake_rpc)
    return alive_processes, launched_roots


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ({storage_locations.STORAGE_ROOT_ENV: "isolated"}, []),
        (
            {
                storage_locations.STORAGE_ROOT_ENV: "isolated",
                storage_locations.ALLOW_ISOLATED_ALLOCATION_REVIEW_ENV: "1",
            },
            ["service"],
        ),
        ({}, ["service"]),
    ],
    ids=["isolated", "isolated-allowed", "not-isolated"],
)
async def test_auto_allocation_review_follows_the_caller_of_the_request(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, settings: dict[str, str], expected: list[str]
) -> None:
    """管理サービス自身の環境に隔離の指定がなくても、要求の呼出元が隔離していれば見直しを起動しない。  pyfltr: allow-comment"""
    monkeypatch.delenv(storage_locations.STORAGE_ROOT_ENV, raising=False)
    reviewed: list[str] = []

    async def review(process: str, _dispatch: object) -> None:
        reviewed.append(process)

    monkeypatch.setattr(allocation_review, "_review", review)
    starts = StartRequests(tmp_path, "service")
    schedule = allocation_review.on_start(starts, Mock())
    with runtime_environment.bind(runtime_environment.CallerContext(settings, tmp_path)):
        schedule(None)
    await asyncio.gather(*starts.tasks)
    assert reviewed == expected


@pytest.mark.parametrize(
    ("b_version", "b_code"),
    [("2.999.0", "newer"), ("2.100.0", "different-code")],
    ids=["newer-version", "same-version-different-code"],
)
@pytest.mark.parametrize(
    "order",
    ["a-running-then-b", "b-first-then-a", "a-exited-then-b-then-a"],
)
def test_isolated_distribution_scope_keeps_owner_generation_in_all_orders(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    b_version: str,
    b_code: str,
    order: str,
) -> None:
    storage = tmp_path / "storage"
    dist_a = _make_distribution(tmp_path, "dist-a", version="2.100.0", marker_code="a")
    dist_b = _make_distribution(tmp_path, "dist-b", version=b_version, marker_code=b_code)
    scope = f"{service_distribution.DISTRIBUTION_SCOPE_PREFIX}{dist_a.resolve()}"
    env = {
        storage_locations.STORAGE_ROOT_ENV: str(storage),
        service_distribution.SCOPE_ENV: scope,
    }
    caller = runtime_environment.CallerContext(env, tmp_path)
    directory = service_transport.namespace(service_transport.plugin_caller(caller, dist_a))
    registry = GenerationRegistry(directory)
    gen_a, _ = service_forward.code_identity(dist_a, directory)
    alive_processes, launched_roots = _install_fake_service(monkeypatch, registry, start_pid=1000)

    if order == "a-running-then-b":
        rec_a = service_forward.ensure_service(caller, dist_a)
        rec_b = service_forward.ensure_service(caller, dist_b)
        assert rec_a["generation"] == rec_b["generation"] == gen_a
        assert rec_a["process"] == rec_b["process"]
        assert launched_roots == [dist_a.resolve()]
    elif order == "b-first-then-a":
        rec_b = service_forward.ensure_service(caller, dist_b)
        rec_a = service_forward.ensure_service(caller, dist_a)
        assert rec_b["generation"] == rec_a["generation"] == gen_a
        assert rec_b["process"] == rec_a["process"]
        assert launched_roots == [dist_a.resolve()]
    else:
        rec_a1 = service_forward.ensure_service(caller, dist_a)
        alive_processes.discard(rec_a1["process"])
        rec_b = service_forward.ensure_service(caller, dist_b)
        rec_a2 = service_forward.ensure_service(caller, dist_a)
        assert rec_a1["generation"] == rec_b["generation"] == rec_a2["generation"] == gen_a
        assert rec_b["process"] == rec_a2["process"]
        assert rec_b["process"] != rec_a1["process"]
        assert launched_roots == [dist_a.resolve(), dist_a.resolve()]

    assert set(registry.generations()) == {gen_a}
    current = registry.current()
    assert current is not None and current["generation"] == gen_a


def test_isolated_distribution_scope_fails_when_owner_missing_and_not_running(
    tmp_path: pathlib.Path,
) -> None:
    storage = tmp_path / "storage"
    missing_owner = tmp_path / "missing-a"
    dist_b = _make_distribution(tmp_path, "dist-b", version="2.999.0", marker_code="b")
    caller = runtime_environment.CallerContext(
        {
            storage_locations.STORAGE_ROOT_ENV: str(storage),
            service_distribution.SCOPE_ENV: f"{service_distribution.DISTRIBUTION_SCOPE_PREFIX}{missing_owner}",
        },
        tmp_path,
    )
    with pytest.raises(FileNotFoundError, match="領域の配布元も存在しません"):
        service_forward.ensure_service(caller, dist_b)


@pytest.mark.parametrize(
    "case",
    [
        "explicit-named-scope",
        "normal-scope",
        "same-source-newer-copy",
        "real-storage-running",
        "real-storage-stopped-present",
        "real-storage-stopped-missing",
    ],
)
def test_non_isolated_or_same_owner_scopes_still_switch_to_newer_version(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    storage = tmp_path / "storage"
    dist_a = _make_distribution(tmp_path, "dist-a", version="2.100.0", marker_code="a")
    if case == "same-source-newer-copy":
        dist_b = _make_distribution(tmp_path, "dist-b", version="2.200.0", marker_code="b", source_origin=dist_a)
    else:
        dist_b = _make_distribution(tmp_path, "dist-b", version="2.200.0", marker_code="b")

    if case == "explicit-named-scope":
        env = {storage_locations.STORAGE_ROOT_ENV: str(storage), service_distribution.SCOPE_ENV: "shared-test"}
    elif case == "normal-scope":
        env = {
            storage_locations.STORAGE_ROOT_ENV: str(storage),
            service_distribution.SCOPE_ENV: service_distribution.NORMAL_SCOPE,
        }
    elif case == "same-source-newer-copy":
        env = {
            storage_locations.STORAGE_ROOT_ENV: str(storage),
            service_distribution.SCOPE_ENV: f"{service_distribution.DISTRIBUTION_SCOPE_PREFIX}{dist_a.resolve()}",
        }
    else:
        monkeypatch.setattr(
            service_distribution, "normal_namespace", lambda _caller: tmp_path / "real-state" / "services" / "agents-server"
        )
        env = {
            service_distribution.SCOPE_ENV: f"{service_distribution.DISTRIBUTION_SCOPE_PREFIX}{dist_a.resolve()}",
        }

    caller = runtime_environment.CallerContext(env, tmp_path)
    directory = service_transport.namespace(service_transport.plugin_caller(caller, dist_a))
    registry = GenerationRegistry(directory)
    gen_b, _ = service_forward.code_identity(dist_b, directory)
    alive_processes, _ = _install_fake_service(monkeypatch, registry, start_pid=2000)

    rec_a = service_forward.ensure_service(caller, dist_a)
    if case in {"real-storage-stopped-present", "real-storage-stopped-missing"}:
        alive_processes.discard(rec_a["process"])
    if case == "real-storage-stopped-missing":
        shutil.rmtree(dist_a)

    rec_b = service_forward.ensure_service(caller, dist_b)
    assert rec_b["generation"] == gen_b
    current = registry.current()
    assert current is not None and current["generation"] == gen_b


def test_copied_usage_observations_db_drives_the_guard_in_isolated_storage(
    tmp_path: pathlib.Path,
) -> None:
    source_root = tmp_path / "real-storage"
    isolated_root = tmp_path / "isolated-storage"
    now = 1_800_000_000.0
    resets_at = now + 5 * 86400.0
    source_caller = runtime_environment.CallerContext({storage_locations.STORAGE_ROOT_ENV: str(source_root)}, tmp_path)
    with runtime_environment.bind(source_caller):
        usage_observation.observe(
            [
                usage_observation.QuotaWindow(
                    engine="claude",
                    account="acct-1",
                    window_id="seven_day",
                    used_percent=24.0,
                    resets_at=resets_at,
                    observed_at=now - 4 * 3600.0,
                    contract="max",
                    duration_seconds=7 * 86400.0,
                )
            ],
            setting_signature="sig",
            active_seconds=0.0,
        )
        usage_observation.observe(
            [
                usage_observation.QuotaWindow(
                    engine="claude",
                    account="acct-1",
                    window_id="seven_day",
                    used_percent=25.0,
                    resets_at=resets_at,
                    observed_at=now - 60.0,
                    contract="max",
                    duration_seconds=7 * 86400.0,
                )
            ],
            setting_signature="sig",
            active_seconds=0.0,
        )
        source_db = usage_observation._database_path(usage_observation.state_dir())
        _expected_window, expected_prediction = claude_quota_guard.observed(now=now)

    dst_db = isolated_root / "state" / "agent-toolkit" / "usage-observations.sqlite3"
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f"file:{source_db.resolve()}?mode=ro", uri=True)
    dst = sqlite3.connect(dst_db)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()

    isolated_caller = runtime_environment.CallerContext({storage_locations.STORAGE_ROOT_ENV: str(isolated_root)}, tmp_path)
    with runtime_environment.bind(isolated_caller):
        _actual_window, actual_prediction = claude_quota_guard.observed(now=now)

    assert actual_prediction == expected_prediction
    assert actual_prediction.kind == "sufficient"
