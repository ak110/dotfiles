import re

import pytest

from agent_toolkit._atk.loop import supervisor_lines
from agent_toolkit._atk.loop.supervisor_records import PendingItem

_MESSAGE = "msg-1798259569842778503-circe-2092"
_UWI = "20261226-115746-102.md"


@pytest.mark.parametrize(
    ("item", "utterance"),
    [
        ({"id": "uwi-a", "uwi_answered": _UWI, "target_repo": "repo"}, f"UWI {_UWI}"),
        ({"id": "awi-a", "awi": _UWI, "target_repo": "repo"}, f"WI {_UWI}"),
    ],
)
def test_a_user_utterance_carries_one_startable_command(item: PendingItem, utterance: str) -> None:
    line = supervisor_lines.item_line(item)
    assert re.findall(r"`atk agents start --role user-reply --param 発話='([^']+)' --label \S+ ", line) == [utterance]


@pytest.mark.parametrize(
    "item",
    [
        {"id": "uwi-a", "uwi_answered": _UWI, "target_repo": "repo", "choice_only": True},
        {"id": _MESSAGE, "note": "時機外のMR。保留して"},
    ],
)
def test_choices_and_notes_do_not_ask_for_a_reply_delegate(item: PendingItem) -> None:
    assert "--role user-reply" not in supervisor_lines.item_line(item)


def test_only_launchable_items_share_the_reply_guidance() -> None:
    shown: set[str] = set()
    for item in ("choice_only", "held"):
        skipped: PendingItem = {
            "id": "skip",
            "uwi_answered": _UWI,
            "choice_only": item == "choice_only",
            "held": item == "held",
        }
        assert "すぐ答えられる質問" not in supervisor_lines.item_line(skipped, shown)
    lines = [supervisor_lines.item_line({"id": name, "uwi_answered": name}, shown) for name in (_UWI, "other.md")]
    assert "".join(lines).count("すぐ答えられる質問") == 1
    assert all("atk wi start-processing" in line for line in lines)
