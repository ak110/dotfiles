BOUNDARY_TOKENS = 385_000
ORCHESTRATOR_BOUNDARY_TOKENS = 280_000
"""process-loopのオーケストレーターへ交代を求めさせる目安。

オーケストレーターは1日に数千回応答し、応答のたびに会話全体を読み直すため、交代の立ち上げの費用と読み直しの費用の合計が小さい位置に置く。
2026年12月16日10時からの24時間の実測（起動後のコンテキスト約12万、1応答の増分約1,200、交代1回約2.3ドル）で合計が最小になるのは約28万である。
pyfltr: allow-comment(判断の理由)
"""
HANDOFF_MIN_RESPONSES = 25
"""通知を受けた委譲先が、残る作業を後任へ渡す応答数の目安。

これ以下なら、後任が資料を読み直す費用の方が大きい。根拠は設計記録design-lanes.md「レーン担当の会話を分ける条件」にある。
pyfltr: allow-comment(判断の理由)
"""
HOST_FALLBACK_TOKENS = 500_000
ROTATION_CEILING_TOKENS = HOST_FALLBACK_TOKENS * 9 // 10
"""ホストの安全網より先に交代させるため、安全網の9割に置く。 pyfltr: allow-comment(判断の理由)"""

CODEX_LONG_CONTEXT_TOKENS = 272_000
CODEX_BOUNDARY_TOKENS = 230_000
"""2026年12月13〜18日のeuryaleでは、Codexの費用の半分が入力27.2万超の応答で、委譲先は38.5万の通知の後も約200応答
を続けた。 pyfltr: allow-comment(判断の理由)
"""
CODEX_ROTATION_CEILING_TOKENS = 255_000
CODEX_FALLBACK_TOKENS = 265_000


def boundary_tokens(engine: str | None = None) -> int:
    return CODEX_BOUNDARY_TOKENS if engine == "codex" else BOUNDARY_TOKENS


def orchestrator_boundary_tokens(engine: str | None = None) -> int:
    return min(ORCHESTRATOR_BOUNDARY_TOKENS, boundary_tokens(engine))


def boundary_due(tokens: int | float | None, engine: str | None = None) -> bool:
    return engine != "codex" and tokens is not None and tokens > BOUNDARY_TOKENS


def orchestrator_boundary_due(tokens: int | float | None, engine: str | None = None) -> bool:
    return tokens is not None and tokens > orchestrator_boundary_tokens(engine)


def rotation_ceiling(context_window: int | float | None, engine: str | None = None) -> float:
    ceiling = CODEX_ROTATION_CEILING_TOKENS if engine == "codex" else ROTATION_CEILING_TOKENS
    return min(ceiling, context_window * 0.9) if context_window else ceiling
