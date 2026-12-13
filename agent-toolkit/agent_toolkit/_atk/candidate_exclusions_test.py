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
        ("codex", "usageLimitExceeded", True),
        ("codex", "Codexの接続を開始していない（provider=openai、ordinaryUsageAllowed=false）", True),
        ("codex", "exploreSandboxTimeout:120秒", False),
        ("codex", "modelRejected", True),
        ("agy", "boom", True),
        ("other", "429", True),
    ],
)
def test_excludes_recorded(engine: str, reason: str, expected: bool) -> None:
    assert candidate_exclusions.excludes_recorded(engine, reason) is expected


@pytest.mark.parametrize(
    ("engine", "reason", "expected"),
    [
        ("codex", "usageLimitExceeded", True),
        ("agy", "agyの利用枠が上限に達している（次回リセット=不明、通知=Individual quota reached.）", True),
        ("agy", "Requested model not found", False),
        ("claude", "429:rate_limit", False),
        ("claude", candidate_exclusions.LEGACY_CLAUDE_RATE_LIMIT_REASON, False),
    ],
)
def test_recovers_by_record(engine: str, reason: str, expected: bool) -> None:
    assert candidate_exclusions.recovers_by_record(engine, reason) is expected
