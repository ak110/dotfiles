BOUNDARY_TOKENS = 385_000
HOST_FALLBACK_TOKENS = 500_000
ROTATION_CEILING_TOKENS = HOST_FALLBACK_TOKENS * 9 // 10
"""区切りを待たずに交代させる上限。ホストの安全網より先に交代させるため、安全網の9割に置く。  pyfltr: allow-comment"""


def boundary_due(tokens: int | float | None) -> bool:
    return tokens is not None and tokens > BOUNDARY_TOKENS


def rotation_ceiling(context_window: int | float | None) -> float:
    """交代させる上限。エンジンの上限の9割の方が小さければそちらを使う。  pyfltr: allow-comment"""
    return min(ROTATION_CEILING_TOKENS, context_window * 0.9) if context_window else ROTATION_CEILING_TOKENS
