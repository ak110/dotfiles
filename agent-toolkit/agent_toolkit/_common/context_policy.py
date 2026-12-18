BOUNDARY_TOKENS = 385_000
ORCHESTRATOR_BOUNDARY_TOKENS = 280_000
"""process-loopのオーケストレーターへ交代を求めさせる目安。  pyfltr: allow-comment

オーケストレーターは1日に数千回応答し、応答のたびに会話全体を読み直すため、交代の立ち上げの費用と読み直しの費用の合計が小さい位置に置く。
2026年12月16日10時からの24時間の実測（起動後の文脈約12万、1応答の増分約1,200、交代1回約2.3ドル）で合計が最小になるのは約28万である。
"""
HOST_FALLBACK_TOKENS = 500_000
ROTATION_CEILING_TOKENS = HOST_FALLBACK_TOKENS * 9 // 10
"""区切りを待たずに交代させる上限。ホストの安全網より先に交代させるため、安全網の9割に置く。  pyfltr: allow-comment"""

CODEX_LONG_CONTEXT_TOKENS = 272_000
"""OpenAIの単価が上がる1応答の入力の大きさ（`model_pricing`の`long_after`）。  pyfltr: allow-comment

超えると入力は2倍、出力は1.5倍になる。
"""
CODEX_BOUNDARY_TOKENS = 230_000
"""Codexの区切りの目安。単価が上がる前に区切れるよう、通知から交代までの伸びを見込んで下げる。  pyfltr: allow-comment

2026年12月13〜18日のeuryaleでは、Codexの費用の半分が入力27.2万超の応答で、委譲先は38.5万の通知の後も約200応答を続けた。
"""
CODEX_ROTATION_CEILING_TOKENS = 255_000
"""Codexのオーケストレーターを区切りを待たずに交代させる上限。委譲先の安全網より先に交代させる。  pyfltr: allow-comment"""
CODEX_DELEGATE_FALLBACK_TOKENS = 265_000
"""agents_serverが起動するCodexのthreadの自動圧縮の上限（安全網）。  pyfltr: allow-comment

対話のCodexの配布設定は`HOST_FALLBACK_TOKENS`のまま。
"""


def boundary_tokens(engine: str | None = None) -> int:
    return CODEX_BOUNDARY_TOKENS if engine == "codex" else BOUNDARY_TOKENS


def orchestrator_boundary_tokens(engine: str | None = None) -> int:
    return min(ORCHESTRATOR_BOUNDARY_TOKENS, boundary_tokens(engine))


def boundary_due(tokens: int | float | None, engine: str | None = None) -> bool:
    return tokens is not None and tokens > boundary_tokens(engine)


def orchestrator_boundary_due(tokens: int | float | None, engine: str | None = None) -> bool:
    return tokens is not None and tokens > orchestrator_boundary_tokens(engine)


def rotation_ceiling(context_window: int | float | None, engine: str | None = None) -> float:
    """交代させる上限。エンジンの上限の9割の方が小さければそちらを使う。  pyfltr: allow-comment"""
    ceiling = CODEX_ROTATION_CEILING_TOKENS if engine == "codex" else ROTATION_CEILING_TOKENS
    return min(ceiling, context_window * 0.9) if context_window else ceiling
