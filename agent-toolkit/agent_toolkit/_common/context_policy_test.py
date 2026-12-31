from agent_toolkit._common import context_policy, model_pricing


def test_rotation_ceiling_stays_below_the_host_fallback_and_the_engine_window() -> None:
    assert context_policy.BOUNDARY_TOKENS < context_policy.rotation_ceiling(None) < context_policy.HOST_FALLBACK_TOKENS
    assert context_policy.rotation_ceiling(400_000) == 360_000
    assert context_policy.rotation_ceiling(1_000_000) == context_policy.ROTATION_CEILING_TOKENS


def test_antigravity_orchestrator_rotates_before_its_smaller_host_fallback() -> None:
    assert (
        context_policy.orchestrator_boundary_tokens("agy")
        < context_policy.rotation_ceiling(1_000_000, "agy")
        < context_policy.ANTIGRAVITY_FALLBACK_TOKENS
        < context_policy.HOST_FALLBACK_TOKENS
    )


def test_codex_hands_off_and_compacts_before_the_long_context_price() -> None:
    long_after = {price.long_after for name, price in model_pricing.MODEL_PRICES.items() if name.startswith("gpt-")}
    assert long_after == {context_policy.CODEX_LONG_CONTEXT_TOKENS}
    assert (
        context_policy.boundary_tokens("codex")
        < context_policy.rotation_ceiling(None, "codex")
        < context_policy.CODEX_FALLBACK_TOKENS
        < context_policy.CODEX_LONG_CONTEXT_TOKENS
    )
    assert context_policy.orchestrator_boundary_tokens("codex") == context_policy.CODEX_BOUNDARY_TOKENS
    assert context_policy.orchestrator_boundary_tokens("claude") == context_policy.ORCHESTRATOR_BOUNDARY_TOKENS
    assert not context_policy.boundary_due(context_policy.CODEX_BOUNDARY_TOKENS + 1, "codex")
    assert not context_policy.boundary_due(context_policy.CODEX_BOUNDARY_TOKENS + 1, "claude")
