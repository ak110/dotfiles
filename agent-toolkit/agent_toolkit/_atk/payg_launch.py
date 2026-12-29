from __future__ import annotations

from agent_toolkit._atk import claude_connection, codex_connection, config_resolution


def available(engine: str, model_type: str, *, include_reservations: bool = True) -> bool:
    """記録の読み直しを呼ばないよう、Claudeでは接続の順（読み直しを伴う）を組まず、従量課金の接続の設定の有無
    で判定する。 pyfltr: allow-comment(判断の理由)
    """
    role = codex_connection.role_of(model_type)
    if engine == "claude":
        if not include_reservations:
            return (
                config_resolution.payg_budget_status("claude", include_reservations=False).allowed
                and claude_connection.payg_configured() is True
            )
        return (
            config_resolution.payg_budget_status("claude").allowed
            and claude_connection.managed()
            and bool(claude_connection.candidates(role, payg_mode="only").connections)
        )
    if engine == "codex":
        return (
            config_resolution.payg_budget_status("codex", include_reservations=include_reservations).allowed
            and codex_connection.managed()
            and bool(codex_connection.provider_entries(role, payg_mode="only"))
        )
    return False
