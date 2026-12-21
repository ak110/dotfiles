"""従量課金の接続で工程の候補を起動できるかの判定。agents_serverの起動とprocess-loopで共有する。  pyfltr: allow-comment"""

from __future__ import annotations

from agent_toolkit._atk import claude_connection, codex_connection, config_resolution


def available(engine: str, model_type: str, *, include_reservations: bool = True) -> bool:
    """週予算が残り、従量課金の接続が設定されているかを返す。  pyfltr: allow-comment

    表示は`include_reservations=False`を渡す。未確定の仮計上の精算を呼ばないよう、
    Claudeでは接続の順（精算を伴う）を組まず、従量課金の接続の設定の有無で判定する。
    """
    role = codex_connection.role_of(model_type)
    if engine == "claude":
        if not include_reservations:
            return (
                config_resolution.payg_budget_status("claude", include_reservations=False).allowed
                and claude_connection.payg_configured()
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
