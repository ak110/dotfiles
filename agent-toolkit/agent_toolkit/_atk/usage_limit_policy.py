from agent_toolkit._atk import config


def should_wait(engine: str, limit_type: str | None) -> bool:
    """利用上限の種類と期間配分の上限の方針から解除待機の要否を返す。  pyfltr: allow-comment"""
    if engine not in {"claude", "codex"}:
        raise ValueError(f"利用上限の待機方針がないengine: {engine}")
    policy = config.limit_policy(engine).wait
    return policy == "always" or (policy == "five-hour" and limit_type == "five_hour")
