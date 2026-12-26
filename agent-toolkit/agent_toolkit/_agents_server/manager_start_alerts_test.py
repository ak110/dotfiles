from __future__ import annotations

import contextlib
import logging
import time

import pytest

from agent_toolkit._agents_server import backends, launch_admission
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._atk import config as _atk_config
from agent_toolkit._atk import operations
from agent_toolkit._common import antigravity_cli, claude_quota_guard, codex_reserve
from agent_toolkit._testing.agents_server_support import FakeBackend, _install_backend

pytestmark = pytest.mark.usefixtures("agents_server_isolation", "subscription_only_backend")


@pytest.mark.parametrize(
    ("engine", "reason", "alerted"),
    [
        ("agy", antigravity_cli.describe_quota("観測残量0%", None), False),
        ("claude", claude_quota_guard.REASON_PREFIX, False),
        ("codex", "usageLimitExceeded", False),
        ("codex", codex_reserve.REASON_PREFIX, False),
        ("agy", "agyのCLIが見つからない", True),
    ],
)
@pytest.mark.asyncio
async def test_only_candidates_skipped_without_a_quota_limit_become_operation_alerts(
    monkeypatch, tmp_path, engine, reason, alerted
):
    following = "claude" if engine != "claude" else "codex"
    monkeypatch.setattr(operations, "_journal_available", lambda _: False)
    check = launch_admission.check

    async def refuse(candidate, *args, **kwargs):
        if candidate[0] == engine:
            raise backends.StartCandidateUnavailable(reason)
        return await check(candidate, *args, **kwargs)

    monkeypatch.setattr(launch_admission, "check", refuse)
    logger = logging.getLogger("agent-toolkit.agents-server.mcp")
    with contextlib.closing(logging.FileHandler(tmp_path / "agents-server.log", encoding="utf-8")) as handler:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        logger.addHandler(handler)
        try:
            async with server_manager.AgentsServerManager() as manager:
                for name in (engine, following):
                    _install_backend(manager, name, FakeBackend(manager.sessions, name))
                for index in range(3):
                    candidates = [(engine, f"limited-{index}", "medium"), (following, "opus", "medium")]
                    monkeypatch.setattr(
                        _atk_config, "parse_unresolved_model_candidates", lambda *_a, _found=candidates, **_k: _found
                    )
                    assert (await manager.start("execute", "作業", str(tmp_path)))["engine"] == following
        finally:
            logger.removeHandler(handler)
    row = next(row for row in operations.check(tmp_path, [], time.time()) if row["name"] == "agents-server.log")
    assert row["status"] == "ok"
    assert [item["count"] for item in row["candidates"]] == ([3] if alerted else [])
