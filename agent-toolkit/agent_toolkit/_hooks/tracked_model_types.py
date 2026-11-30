"""process-loopが所要時間を観測する`agents_server`の`model_type`。"""

from __future__ import annotations

TRACKED_MODEL_TYPES: frozenset[str] = frozenset(
    {
        "execute",
        "orchestrate",
        "review",
        "chores",
    }
)
