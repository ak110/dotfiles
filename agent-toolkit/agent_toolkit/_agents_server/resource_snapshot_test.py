"""公開session操作と共有状態の一覧から資源記録の契約を検証する。"""

import argparse
import contextlib
import datetime
import json
import logging
import pathlib
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from agent_toolkit._agents_server import (
    commands,
    logging_config,
    resource_snapshot,
    shared_roots,
    state,
    status_file,
)
from agent_toolkit._agents_server.manager import AgentsServerManager
from agent_toolkit._atk import config
from agent_toolkit._common import session_registry
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.agents_server_support import FakeBackend, _complete, install_backend

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@contextlib.asynccontextmanager
async def _manager(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, engine: str = "codex"
) -> AsyncGenerator[AgentsServerManager]:
    writer = status_file.StatusFileWriter(
        {},
        shared_roots.StatusFileIdentity("root-a", "root.json", None),
        state_root=tmp_path,
    )
    async with AgentsServerManager(writer) as manager:
        install_backend(manager, engine, FakeBackend(manager.sessions, engine))
        monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda _name, **_kwargs: [(engine, "model", "high")])
        yield manager


def _snapshots(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    return [
        json.loads(record.getMessage().removeprefix("resource_snapshot "))
        for record in caplog.records
        if record.getMessage().startswith("resource_snapshot ")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["claude", "codex", "agy"])
async def test_resource_snapshot_follows_public_session_lifecycle(
    engine: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _manager(tmp_path, monkeypatch, engine) as manager:
        # loggerのhandlerの退避と回収は`pytest_plugin`の自動fixtureが行う。
        path = logging_config.configure_logging()
        try:
            started = await manager.start("plan", "秘密の本文を記録しない", str(tmp_path))
            session = manager.sessions[started["session_id"]]
            await manager.send_message(session.session_id, "稼働中の追送")
            _complete(session)
            await manager.send_message(session.session_id, "次の作業")
            _complete(session)
            await manager.kill(session.session_id, stop=True)
            await manager.send_message(session.session_id, "保持状態から再開")
            resumed = manager.sessions[session.session_id]
            _complete(resumed)
            await manager_conversation.wait(manager)
            session_registry.publish(
                "restored",
                state=session_registry.PublicationState.RESULT_COMPLETED,
                engine=engine,
                cwd=str(tmp_path),
                model="model",
                effort="high",
                turn_seq=7,
            )
            await manager.send_message("restored", "登録簿から再開")
            _complete(manager.sessions["restored"])
            await manager_conversation.wait(manager)
            await manager.close()
            snapshots = [
                json.loads(line.split("resource_snapshot ", 1)[1])
                for line in path.read_text(encoding="utf-8").splitlines()
                if " resource_snapshot " in line
            ]
            assert [(row["event"], row["turn_seq"], row["running_total"]) for row in snapshots] == [
                ("start", 1, 1),
                ("terminal", 1, 0),
                ("start", 2, 1),
                ("terminal", 2, 0),
                ("start", 3, 1),
                ("terminal", 3, 0),
                ("start", 8, 1),
                ("terminal", 8, 0),
            ]
            assert all(row["root_session_id"] == "root-a" for row in snapshots)
            assert [row["session_id"] for row in snapshots] == [session.session_id] * 6 + ["restored"] * 2
            assert all(datetime.datetime.fromisoformat(row["time"]).tzinfo is not None for row in snapshots)
            assert all(row["counts_complete"] and row["available_memory_bytes"] > 0 for row in snapshots)
            assert all(row["running_by_root"] == {} for row in snapshots if row["event"] == "terminal")
            assert "秘密の本文" not in path.read_text(encoding="utf-8")
        finally:
            await manager.close()


@pytest.mark.asyncio
async def test_resource_snapshot_counts_shared_live_sessions(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with _manager(tmp_path, monkeypatch) as manager:
        caplog.set_level(logging.INFO, logger="agent-toolkit.agents-server.resources")
        now = datetime.datetime.now(datetime.UTC)
        for root, name, entries, age in [
            ("root-a", "root.json", [("other-parent", "running", "1"), ("codex-session", "completed", "1")], 0),
            ("root-a", "other-parent.json", [("grandchild", "running", "2"), ("duplicate", "running", "1")], 0),
            ("root-a", "duplicate.json", [("duplicate", "completed", "2")], 0),
            ("root-b", "root.json", [("other-root-child", "running", "1")], 0),
            ("root-b", "stale.json", [("stale", "running", "9")], 121),
        ]:
            directory = tmp_path / "agents-server" / root
            directory.mkdir(parents=True, exist_ok=True)
            (directory / name).write_text(
                json.dumps(
                    {
                        "version": 1,
                        "heartbeat_at": (now - datetime.timedelta(seconds=age)).isoformat(),
                        "sessions": [
                            {"session_id": identifier, "status": status, "updated_at": f"2026-12-12T00:00:0{stamp}Z"}
                            for identifier, status, stamp in entries
                        ],
                    }
                ),
                encoding="utf-8",
            )
        parser = argparse.ArgumentParser()
        commands.build_parser(parser)

        assert commands.dispatch(parser.parse_args(["list"]), environment={}) == 0
        started = await manager.start("plan", "調査", str(tmp_path))
        session = manager.sessions[started["session_id"]]
        _complete(session)
        await manager.close()
        rows = _snapshots(caplog)
        assert [(row["event"], row["running_by_root"]) for row in rows] == [
            ("start", {"root-a": 3, "root-b": 1}),
            ("terminal", {"root-a": 2, "root-b": 1}),
        ]
        assert [row["running_total"] for row in rows] == [4, 3]
        assert all(row["counts_complete"] for row in rows)


@pytest.mark.usefixtures("local_time_jst")
def test_inactive_roots_do_not_enlarge_resource_log(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.datetime(2026, 12, 11, tzinfo=datetime.UTC)
    clock = SimpleNamespace(now=lambda: now)
    monkeypatch.setattr(resource_snapshot, "datetime", SimpleNamespace(datetime=clock, UTC=datetime.UTC))
    monkeypatch.setattr(resource_snapshot, "os", SimpleNamespace(name="posix", getloadavg=lambda: (1.0, 1.0, 1.0)))
    monkeypatch.setattr(resource_snapshot.psutil, "virtual_memory", lambda: SimpleNamespace(available=1024))
    session = state.SessionState("live-session", str(tmp_path))
    path = logging_config.configure_logging()
    for inactive_count in (0, 128):
        for index in range(inactive_count):
            (tmp_path / "agents-server" / f"inactive-{index:04d}").mkdir(parents=True)
        resource_snapshot.record(
            "start", session, root_session_id="root-a", sessions={session.session_id: session}, state_root=tmp_path
        )
    logging_config.flush_logging()
    first, second = path.read_bytes().splitlines(keepends=True)
    assert b'"running_by_root": {"root-a": 1}' in first
    assert len(first) == len(second)
    assert b'"time": "2026-12-11T09:00:00+09:00"' in first


@pytest.mark.asyncio
@pytest.mark.parametrize("platform_name", ["posix", "nt"])
@pytest.mark.parametrize("broken_payload", ["{", '{"heartbeat_at": 123, "sessions": []}'])
async def test_resource_snapshot_failure_does_not_fail_session(
    platform_name: str,
    broken_payload: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """状態欠損とOS値の取得失敗はゼロ件にせず、Windowsのloadは取得せず、sessionの完了は妨げない。"""
    async with _manager(tmp_path, monkeypatch) as manager:
        caplog.set_level(logging.INFO, logger="agent-toolkit.agents-server.resources")
        directory = tmp_path / "agents-server" / "broken-root"
        directory.mkdir(parents=True)
        (directory / "root.json").write_text(broken_payload, encoding="utf-8")
        load = Mock(side_effect=OSError("load unavailable"))
        monkeypatch.setattr(resource_snapshot, "os", SimpleNamespace(name=platform_name, getloadavg=load))
        monkeypatch.setattr(resource_snapshot.psutil, "virtual_memory", Mock(side_effect=OSError("memory unavailable")))
        started = await manager.start("plan", "調査", str(tmp_path))
        _complete(manager.sessions[started["session_id"]])
        assert (await manager_conversation.wait(manager))["status"] == "completed"
        await manager.close()
        rows = _snapshots(caplog)
        assert len(rows) == 2
        assert all(row["running_total"] is None and row["counts_complete"] is False for row in rows)
        assert all(row["running_by_root"] is None for row in rows)
        assert [row["observed_running_total"] for row in rows] == [1, 0]
        assert [row["observed_running_by_root"] for row in rows] == [{"root-a": 1}, {}]
        assert all(row["available_memory_bytes"] is None and row["load_average_1_5_15"] is None for row in rows)
        assert all(row["state_read_failures"] and len(row["unavailable_fields"]) == 2 for row in rows)
        if platform_name == "nt":
            load.assert_not_called()
