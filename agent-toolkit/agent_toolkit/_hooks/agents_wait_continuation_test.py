import json

from agent_toolkit._agents_server import shared_layout
from agent_toolkit._common.file_lock import acquire_lock, release_lock
from agent_toolkit._hooks import stop
from agent_toolkit._testing import agent_rows


def test_stop_asks_for_a_running_agent_until_the_wait_or_the_delegate_owns_its_end(monkeypatch):
    owner, child = "wait-owner", "a2-remaining"
    for name in ("AGENT_TOOLKIT_DELEGATED_SESSION", "AGENT_TOOLKIT_OWNER_SESSION", "CODEX_THREAD_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", owner)
    agent_rows.start(child, owner)
    payload = json.dumps({"session_id": owner})
    result = stop.evaluate(payload)
    assert "decision" not in result
    reason = result["hookSpecificOutput"]["additionalContext"]
    assert isinstance(reason, str)
    assert child in reason and "atk agents wait" in reason

    lock_path = shared_layout.status_directory(owner) / "wait-locks" / "root.json.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w+b") as stream:
        acquire_lock(stream)
        try:
            assert not stop.evaluate(payload)
        finally:
            release_lock(stream)

    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    assert not stop.evaluate(json.dumps({"session_id": owner, "last_assistant_message": f"待機中: {child}"}))
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION")
    agent_rows.finish(child)
    agent_rows.receive(child)
    assert stop.evaluate(payload) == {"terminalSequence": "\a"}
