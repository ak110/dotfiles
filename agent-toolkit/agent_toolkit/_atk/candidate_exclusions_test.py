"""`_atk/candidate_exclusions.py`の振る舞いを検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import pytest

from agent_toolkit._atk import candidate_exclusions


@pytest.mark.parametrize(
    ("engine", "reason", "expected"),
    [
        ("claude", candidate_exclusions.LEGACY_CLAUDE_RATE_LIMIT_REASON, False),
        ("claude", "429:seven_day", True),
        ("codex", candidate_exclusions.LEGACY_CLAUDE_RATE_LIMIT_REASON, True),
        ("codex", "usageLimitExceeded", False),
        ("codex", "Codexの接続を開始していない（provider=openai、ordinaryUsageAllowed=false）", False),
        ("codex", "exploreSandboxTimeout:120秒", False),
        ("codex", "modelRejected", True),
        ("agy", "boom", True),
        ("other", "429", True),
    ],
)
def test_excludes_recorded(engine: str, reason: str, expected: bool) -> None:
    assert candidate_exclusions.excludes_recorded(engine, reason) is expected
