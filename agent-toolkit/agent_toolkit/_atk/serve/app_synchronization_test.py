import asyncio
import os
import pathlib
import subprocess

import pytest

from agent_toolkit._atk.serve import runtime, shell_routes, state, wi_operations
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._testing.serve_support import _BlockingSync, _sync_app, _three_screen_app


@pytest.mark.asyncio
async def test_event_stream_outlives_the_response_timeout(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "SSE_HEARTBEAT_SEC", 0.02)
    app = _three_screen_app(tmp_path)
    app.config["RESPONSE_TIMEOUT"] = 0.1
    received = b""
    async with app.test_client().request("/api/updates") as connection:
        await connection.send_complete()
        while received.count(b"event: heartbeat") < 20:
            received += await connection.receive()
        await connection.disconnect()


@pytest.mark.asyncio
async def test_concurrent_sync_requests_share_one_pull(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    synchronize = _BlockingSync()
    monkeypatch.setattr(_wi_sync, "synchronize", synchronize)
    app = _sync_app(tmp_path, wi_operations.Operations(tmp_path))
    tasks = [asyncio.create_task(app.test_client().post("/api/sync")) for _ in range(4)]
    await asyncio.to_thread(synchronize.started.wait)
    await asyncio.sleep(0)
    synchronize.release.set()
    responses = await asyncio.gather(*tasks)
    assert synchronize.calls == 1
    assert [await response.get_json() for response in responses] == [{"synced": True}] * 4


@pytest.mark.asyncio
async def test_sync_after_a_save_does_not_join_the_one_in_progress(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synchronize = _BlockingSync()
    monkeypatch.setattr(_wi_sync, "synchronize", synchronize)
    operations = wi_operations.Operations(tmp_path)
    current = runtime.ServeRuntime(operations, runtime.BoundedWorkers(1), state.ServeState(tmp_path))
    earlier = asyncio.create_task(current.synchronize())
    await asyncio.to_thread(synchronize.started.wait)
    later = asyncio.create_task(current.synchronize_after_save())
    await asyncio.sleep(0)
    synchronize.release.set()
    await asyncio.gather(earlier, later)
    assert synchronize.calls == 2


@pytest.mark.asyncio
async def test_sync_api_git_failure_returns_check_and_retry_action(tmp_path: pathlib.Path) -> None:
    root = tmp_path / "notes with space"
    root.mkdir()

    class _FailingSyncOperations(wi_operations.Operations):
        def sync(self) -> bool:
            raise subprocess.CalledProcessError(1, ["git", "pull"])

    app = _sync_app(root, _FailingSyncOperations(root))
    response = await app.test_client().post("/api/sync", json={})

    assert response.status_code == 500
    body = await response.get_json()
    assert set(body) == {"error", "next_action", "code"}
    assert body["code"] == "git_sync_failed"
    assert body["error"] == "Git同期に失敗しました"
    assert body["next_action"] == wi_operations.git_failure_next_action(root, app.config["PLANS_CONTEXT"].hostname)
    quoted_root = subprocess.list2cmdline([str(root.resolve())]) if os.name == "nt" else f"'{root.resolve()}'"
    assert f"`git -C {quoted_root} status`" in body["next_action"]
    assert "「今すぐ同期」" in body["next_action"]


@pytest.mark.asyncio
async def test_update_streams_are_limited_and_closed_ones_free_a_place(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shell_routes, "_STREAM_LIMIT", 1)
    app = _three_screen_app(tmp_path)
    client = app.test_client()
    async with client.request("/api/updates") as opened:
        await opened.send_complete()
        await opened.receive()
        refused = await client.get("/api/updates")
        assert refused.status_code == 503
        assert "閉じて" in (await refused.get_json())["error"]
        await opened.disconnect()
    while app.config["SERVE_STATE"].open_streams:
        await asyncio.sleep(0.01)
    async with client.request("/api/updates") as reopened:
        await reopened.send_complete()
        assert await reopened.receive()
        await reopened.disconnect()
