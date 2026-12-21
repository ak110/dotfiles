"""利用枠の観測DBが別接続でロックされている間の並行`start`と、非競合エラーの伝達を検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import pathlib
import sqlite3
import threading
import time
from collections.abc import AsyncGenerator

import pytest

from agent_toolkit._agents_server import manager_start_lifecycle, session_errors
from agent_toolkit._atk import config as _atk_config
from agent_toolkit._atk import usage_refresh
from agent_toolkit._common import usage_observation, usage_settings
from agent_toolkit._testing.agents_server_support import _manager_with_fake

pytestmark = pytest.mark.usefixtures("subscription_only_backend", "agents_server_isolation")


def _seed_claude_observation(state_root: pathlib.Path, *, used_percent: float, now: float) -> pathlib.Path:
    usage_settings.record_metadata("claude", {"account": "acct-1", "contract": "max"}, observed_at=now)
    usage_refresh.record_claude_report(
        {
            "rate_limits": {
                "limits": [
                    {"kind": "session", "percent": 10.0, "resets_at": int(now + 3600)},
                    {"kind": "weekly_all", "percent": used_percent, "resets_at": int(now + 4 * 86400)},
                ]
            }
        },
        contract="max",
    )
    return state_root / "usage-observations.sqlite3"


@contextlib.asynccontextmanager
async def _temporary_exclusive_lock(db_path: pathlib.Path, hold_seconds: float) -> AsyncGenerator[None]:
    ready = threading.Event()
    stop = threading.Event()

    def run_lock() -> None:
        conn = sqlite3.connect(db_path, timeout=0.0)
        try:
            conn.execute("BEGIN EXCLUSIVE")
            ready.set()
            stop.wait(timeout=hold_seconds)
            conn.commit()
        finally:
            conn.close()

    thread = threading.Thread(target=run_lock)
    thread.start()
    await asyncio.to_thread(ready.wait)
    try:
        yield
    finally:
        stop.set()
        await asyncio.to_thread(thread.join)


@pytest.mark.asyncio
async def test_parallel_starts_wait_for_locked_usage_db_and_enforce_quota_judgment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """別接続で観測DBを排他ロック中に並行起動しても、解除後に利用枠判定を実行して全件起動できる。  pyfltr: allow-comment"""
    state_root = usage_observation.state_dir()
    now = datetime.datetime.now(datetime.UTC).timestamp()
    db_path = _seed_claude_observation(state_root, used_percent=20.0, now=now)
    monkeypatch.setattr(
        _atk_config,
        "parse_unresolved_model_candidates",
        lambda _model_type, **_kwargs: [("claude", "sonnet", "high")],
    )

    async with _temporary_exclusive_lock(db_path, 0.35):
        with manager_start_lifecycle.CLAUDE_QUOTA_NEW_WORK.set(True):
            async with _manager_with_fake("claude") as (manager, backend):
                results = await asyncio.gather(
                    manager.start("execute", "調査1", str(tmp_path)),
                    manager.start("execute", "調査2", str(tmp_path)),
                    manager.start("execute", "調査3", str(tmp_path)),
                )
                assert [item["status"] for item in results] == ["running", "running", "running"]
                assert len(backend.start_calls) == 3

    # 判定を省略せず、ロック解除後に上限超過（95%・残4日）を読めば起動を拒否する。  pyfltr: allow-comment
    time.sleep(0.01)
    _seed_claude_observation(state_root, used_percent=95.0, now=datetime.datetime.now(datetime.UTC).timestamp())
    async with _temporary_exclusive_lock(db_path, 0.2):
        with manager_start_lifecycle.CLAUDE_QUOTA_NEW_WORK.set(True):
            async with _manager_with_fake("claude") as (manager, backend):
                with pytest.raises((session_errors.CandidatesQuotaExhausted, RuntimeError)):
                    await manager.start("execute", "上限確認", str(tmp_path))
                assert not backend.start_calls


@pytest.mark.asyncio
async def test_start_propagates_non_lock_usage_db_error_without_waiting(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """ロック競合以外のDB破損・スキーマ異常は待機せずエラーとして伝達する。  pyfltr: allow-comment"""
    state_root = usage_observation.state_dir()
    now = datetime.datetime.now(datetime.UTC).timestamp()
    db_path = _seed_claude_observation(state_root, used_percent=20.0, now=now)
    monkeypatch.setattr(
        _atk_config,
        "parse_unresolved_model_candidates",
        lambda _model_type, **_kwargs: [("claude", "sonnet", "high")],
    )

    db_path.write_bytes(b"not a valid sqlite3 database")

    started = time.monotonic()
    with manager_start_lifecycle.CLAUDE_QUOTA_NEW_WORK.set(True):
        async with _manager_with_fake("claude") as (manager, backend):
            with pytest.raises(ValueError, match="利用枠の観測DBを開けません:"):
                await manager.start("execute", "異常伝達確認", str(tmp_path))
            assert not backend.start_calls
    assert time.monotonic() - started < 3.0
