"""ペース保護の対象外の役割（監査役・公開担当）の起動の試験。  pyfltr: allow-comment"""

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
