import pytest

from agent_toolkit._common import completion_exit

_REPORTED = [
    {"type": "user", "message": {"content": "依頼"}},
    {"type": "assistant", "message": {"content": [{"type": "text", "text": "報告"}]}},
]


@pytest.mark.parametrize(
    ("entry", "starts"),
    [
        ({"isMeta": True, "turnOrigin": "scheduled", "message": {"content": "予約した点検"}}, True),
        ({"isMeta": True, "turnOrigin": "peer", "message": {"content": "照会"}}, True),
        ({"isMeta": True, "turnOrigin": "system", "message": {"content": []}}, False),
        ({"isMeta": True, "message": {"content": "Stop hook feedback:\\n続ける"}}, False),
    ],
    ids=["scheduled", "peer", "wake-after-stop-hook", "stop-hook-feedback"],
)
def test_machine_input_starts_a_turn_but_a_stop_hook_continues_it(entry: dict, starts: bool) -> None:
    entries = [*_REPORTED, {"type": "user", **entry}]
    assert completion_exit.current_turn_start(entries) == (len(entries) if starts else 1)
