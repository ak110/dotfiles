from unittest.mock import Mock

import pytest

from agent_toolkit._agents_server import service


@pytest.mark.parametrize(
    ("coordinator_holds", "shutdown_exit", "expected"),
    [(None, False, True), (False, False, True), (True, False, False), (True, True, True)],
    ids=["no-coordinator", "nothing-to-move", "conversation-to-move", "shutdown-request"],
)
def test_exit_records_retirement_after_shutdown_request_with_finished_conversations(
    coordinator_holds: bool | None, shutdown_exit: bool, expected: bool
) -> None:
    """終了要求で抜けた世代は、担当のturnが終わった会話を残していても退役と記録する。

    会話を移す必要がある終了（引き継ぎ待ちの会話が残る）だけが退役の記録を省く。 pyfltr: allow-comment
    """
    coordinator = None if coordinator_holds is None else Mock(holds_handover=Mock(return_value=coordinator_holds))
    assert service._handed_over(coordinator, shutdown_exit=shutdown_exit) is expected  # noqa: SLF001
