BOUNDARY_TOKENS = 385_000
ORCHESTRATOR_BOUNDARY_TOKENS = 280_000
"""process-loopのオーケストレーターへ交代を求めさせる目安。  pyfltr: allow-comment

オーケストレーターは1日に数千回応答し、応答のたびに会話全体を読み直すため、交代の立ち上げの費用と読み直しの費用の合計が小さい位置に置く。
2026年12月16日10時からの24時間の実測（起動後の文脈約12万、1応答の増分約1,200、交代1回約2.3ドル）で合計が最小になるのは約28万である。
"""
HOST_FALLBACK_TOKENS = 500_000
ROTATION_CEILING_TOKENS = HOST_FALLBACK_TOKENS * 9 // 10
"""区切りを待たずに交代させる上限。ホストの安全網より先に交代させるため、安全網の9割に置く。  pyfltr: allow-comment"""


def boundary_due(tokens: int | float | None) -> bool:
    return tokens is not None and tokens > BOUNDARY_TOKENS


def orchestrator_boundary_due(tokens: int | float | None) -> bool:
    return tokens is not None and tokens > ORCHESTRATOR_BOUNDARY_TOKENS


def rotation_ceiling(context_window: int | float | None) -> float:
    """交代させる上限。エンジンの上限の9割の方が小さければそちらを使う。  pyfltr: allow-comment"""
    return min(ROTATION_CEILING_TOKENS, context_window * 0.9) if context_window else ROTATION_CEILING_TOKENS
