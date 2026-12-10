"""従量課金の接続で工程の候補を起動できるかの判定。agents_serverの起動とprocess-loopで共有する。  pyfltr: allow-comment"""

from __future__ import annotations

from agent_toolkit._atk import claude_connection, codex_connection, config_resolution


def available(engine: str, model_type: str) -> bool:
    """週予算が残り、従量課金の接続が設定されているかを返す。  pyfltr: allow-comment"""
    role = codex_connection.role_of(model_type)
    if engine == "claude":
        return (
            config_resolution.payg_budget_status("claude").allowed
            and claude_connection.managed()
            and bool(claude_connection.candidates(role, payg_mode="only").connections)
        )
    if engine == "codex":
        return (
            config_resolution.payg_budget_status("codex").allowed
            and codex_connection.managed()
            and bool(codex_connection.provider_entries(role, payg_mode="only"))
        )
    return False
