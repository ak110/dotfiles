"""ペース保護の対象外の役割（監査役・公開担当）の起動の試験。  pyfltr: allow-comment"""

import asyncio

import pytest

from agent_toolkit._agents_server.claude_quota_guard_test import _record_claude_weekly
from agent_toolkit._atk import config as atk_config

pytestmark = pytest.mark.usefixtures("subscription_only_backend", "agents_server_isolation")


@pytest.mark.asyncio
@pytest.mark.parametrize("percent", [60.0, 100.0])
@pytest.mark.parametrize("role", ["process-loop-audit", "publication"])
async def test_audit_and_publication_launch_skip_only_the_pace_guard(tmp_path, monkeypatch, percent, role):
    from agent_toolkit._agents_server import mcp_tools, plugin_root, session_errors
    from agent_toolkit._atk.loop import supervisor as sv
    from agent_toolkit._atk.loop.supervisor_test import FakeOps
    from agent_toolkit._testing.agents_server_support_common import _manager_with_fake

    monkeypatch.setattr(
        atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [("claude", "sonnet", "medium")]
    )
    # 週の43%経過で使用率60%はペースの見込みだけで止まり、100%は上限到達で止まる。  pyfltr: allow-comment
    _record_claude_weekly(monkeypatch, percent=percent, remaining_seconds=4 * 86400)
    if role == "process-loop-audit":
        (tmp_path / "supervisor" / sv.WORK_DIRECTORY).mkdir(parents=True, exist_ok=True)
        arguments = sv.Supervisor(tmp_path / "supervisor", FakeOps(tmp_path))._audit_arguments()  # noqa: SLF001
    else:
        document = plugin_root.SERVER_PLUGIN_ROOT / "skills/delegate/roles/publication.subagent.md"
        arguments = {
            "cwd": str(tmp_path),
            "subagent_md_path": "publication",
            "whole_contract_path": str(document),
            "extra_params": {"bump種別": "公開担当が判定", "引き継ぎ記録先": f"{tmp_path / 'pending.md'}（新規）"},
        }
    async with _manager_with_fake("claude") as (manager, claude_backend):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        if percent < 100:
            started = await mcp_tools.start(**arguments)
            assert manager.sessions[started["session_id"]].engine == "claude"
        else:
            with pytest.raises(session_errors.ActionableRuntimeError, match="Claude週次枠の保護"):
                await mcp_tools.start(**arguments)
        # 同じ工程名でも対象外の役割以外の起動はペース保護のまま止まる。  pyfltr: allow-comment
        with pytest.raises(session_errors.ActionableRuntimeError, match="Claude週次枠の保護"):
            await manager.start("execute", "作業", str(tmp_path))
        assert len(claude_backend.start_calls) == (1 if percent < 100 else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role", "percent", "accepted"),
    [
        ("publication", 60.0, True),
        ("process-loop-audit", 60.0, True),
        ("publication", 100.0, False),
        ("exec", 60.0, False),
    ],
)
async def test_successor_launch_follows_the_role_of_the_predecessor(tmp_path, monkeypatch, role, percent, accepted):
    from agent_toolkit._agents_server import launch_requests, mcp_tools, session_errors
    from agent_toolkit._testing.agents_server_support_common import _complete, _manager_with_fake

    monkeypatch.setattr(
        atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [("claude", "sonnet", "medium")]
    )
    now = 2_000_000_000
    _record_claude_weekly(monkeypatch, percent=10.0, remaining_seconds=4 * 86400, now=now)
    async with _manager_with_fake("claude") as (manager, claude_backend):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        record = tmp_path / "handoff.md"
        prompt = f"作業\n引き継ぎ記録先: {record}（新規）"
        started = await mcp_tools.start(str(tmp_path), mode="delegate", prompt=prompt, model_type="execute")
        record.write_text("引き継ぎ内容", encoding="utf-8")
        predecessor = manager.sessions[started["session_id"]]
        predecessor.task_role = f"{role}.subagent.md"
        _complete(predecessor, message="途中経過")
        predecessor.result_delivered = True
        await asyncio.gather(*manager._candidate_tasks)  # noqa: SLF001
        _record_claude_weekly(monkeypatch, percent=percent, remaining_seconds=4 * 86400 - 10, now=now + 10)
        arguments = {"handoff_from": predecessor.session_id, "handoff_record_only": True, "model_type": "execute"}
        if accepted:
            successor = await mcp_tools.start(**arguments)
            assert manager.sessions[successor["session_id"]].task_role == predecessor.task_role
        else:
            with pytest.raises(session_errors.ActionableRuntimeError, match="Claude週次枠の保護"):
                await mcp_tools.start(**arguments)
        assert len(claude_backend.start_calls) == (2 if accepted else 1)
    assert launch_requests.pace_exempt_role(f"{role}.subagent.md") is (role != "exec")


@pytest.mark.asyncio
@pytest.mark.parametrize(("role", "exempt"), [("publication", True), ("exec", False)])
async def test_candidate_switch_before_work_follows_the_role(tmp_path, monkeypatch, role, exempt):
    from agent_toolkit._agents_server import manager_start_lifecycle, unstarted_switch
    from agent_toolkit._testing.agents_server_support_common import _manager_with_fake

    monkeypatch.setattr(
        atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [("claude", "sonnet", "medium")]
    )
    async with _manager_with_fake("claude") as (manager, _backend):
        started = await manager.start("execute", "作業", str(tmp_path))
        session = manager.sessions[started["session_id"]]
        session.task_role = f"{role}.subagent.md"
        session.error = {"configuredModelChanged": True}
        seen: list[bool] = []

        async def restart(*_args, **_kwargs):
            seen.append(manager_start_lifecycle.SUPERVISOR_LAUNCH.get())
            raise RuntimeError("起動の手前まで確かめる")

        monkeypatch.setattr(manager, "_start_with_admission", restart)
        assert not await unstarted_switch.switch(manager, session)
        assert seen == [exempt]
