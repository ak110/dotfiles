BOUNDARY_TOKENS = 385_000
HOST_FALLBACK_TOKENS = 500_000


def boundary_due(tokens: int | None) -> bool:
    return tokens is not None and tokens > BOUNDARY_TOKENS
