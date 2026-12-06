from agent_toolkit._common import context_policy


def test_rotation_ceiling_stays_below_the_host_fallback_and_the_engine_window() -> None:
    assert context_policy.BOUNDARY_TOKENS < context_policy.rotation_ceiling(None) < context_policy.HOST_FALLBACK_TOKENS
    assert context_policy.rotation_ceiling(400_000) == 360_000
    assert context_policy.rotation_ceiling(1_000_000) == context_policy.ROTATION_CEILING_TOKENS
