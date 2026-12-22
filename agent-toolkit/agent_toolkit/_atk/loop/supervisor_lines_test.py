import pytest

from agent_toolkit._atk.loop import supervisor_lines
from agent_toolkit._atk.loop.supervisor_records import PendingItem
from agent_toolkit._common import user_utterance


@pytest.mark.parametrize(
    "item",
    [
        {"id": "uwi-a", "uwi_answered": "a.md", "target_repo": "repo"},
        {"id": "msg-a", "text": "前も直したのに再発している"},
    ],
)
def test_every_user_utterance_carries_the_same_correction_guidance(item: PendingItem) -> None:
    """2026-12-14の対策は伝言だけに案内を足し、UWIの回答の知らせに漏れた。  pyfltr: allow-comment"""
    assert supervisor_lines.item_line(item).count(user_utterance.CORRECTION_GUIDANCE) == 1
