import pytest

from agent_toolkit._common import session_ids


@pytest.mark.parametrize("value", ["a", "_", "-", "aZ09_-"])
def test_valid_session_id(value: str) -> None:
    assert session_ids.valid_session_id(value)


@pytest.mark.parametrize("value", ["", "a\n", "a b", "a/b", "Ａ", "０"])
def test_invalid_session_id(value: str) -> None:
    assert not session_ids.valid_session_id(value)
