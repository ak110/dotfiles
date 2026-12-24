"""観測の試みの後に残る待機を、登録・公開Post・公開Stopへ接続する。"""

import json

import pytest

from agent_toolkit._agents_server import shared_layout, shared_roots, wait_targets
from agent_toolkit._common import session_state
from agent_toolkit._common.file_lock import acquire_lock, release_lock
from agent_toolkit._hooks import posttooluse, stop
from agent_toolkit._testing import legacy_registry


def test_wait_result_keeps_running_target_until_continuation_is_owned(monkeypatch, capsys):
    local, root, remote = "wait-owner", "wait-root", "remaining-worker"
    for name in ("AGENT_TOOLKIT_DELEGATED_SESSION", "AGENT_TOOLKIT_OWNER_SESSION"):
        monkeypatch.delenv(name, raising=False)
    identity = shared_roots.StatusFileIdentity(root, "root.json", None)
    monkeypatch.setattr(shared_roots, "resolve_wait_identity", lambda *_args, **_kwargs: identity)
    monkeypatch.setattr(shared_roots, "resolve_conversation_root_session_id", lambda *_args, **_kwargs: root)
    wait_targets.retain_wait_targets(root, "root.json", [remote])
    legacy_registry.publish(remote, state=legacy_registry.PublicationState.PENDING_RUNNING, cwd="/test")
    session_state.update_state(
        local,
        lambda state: {
            **state,
            "agents_server_sessions": {remote: {"owner_agent_id": "main", "pending_observation": True}},
        },
    )
    assert (
        posttooluse.main(
            json.dumps(
                {"session_id": local, "tool_name": "Bash", "tool_input": {"command": "atk agents wait"}, "tool_response": ""}
            )
        )
        == 0
    )
    capsys.readouterr()
    assert session_state.read_state(local)["agents_server_sessions"][remote]["pending_observation"] is False
    payload = json.dumps({"session_id": local})
    result = stop.evaluate(payload)
    assert "decision" not in result
    reason = result["hookSpecificOutput"]["additionalContext"]
    assert isinstance(reason, str)
    assert remote in reason and "現在有効な待機" in reason and "atk agents wait" in reason

    # CLIの待機所有権があれば、同じ登録・観測履歴でも警告しない。
    lock_path = shared_layout.status_directory(root) / "wait-locks" / "root.json.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w+b") as stream:
        acquire_lock(stream)
        try:
            assert stop.evaluate(payload) == {"terminalSequence": "\a"}
        finally:
            release_lock(stream)

    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    assert not stop.evaluate(json.dumps({"session_id": local, "last_assistant_message": f"待機中: {remote}"}))
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION")
    legacy_registry.publish(remote, state=legacy_registry.PublicationState.RESULT_COMPLETED, cwd="/test")
    assert stop.evaluate(payload) == {"terminalSequence": "\a"}


@pytest.mark.parametrize("failure", [{"exit_code": 1}, {"interrupted": True}])
def test_failed_foreground_wait_does_not_discard_observation(failure, capsys):
    local, remote = "failed-wait-owner", "pending-worker"
    session_state.update_state(
        local,
        lambda state: {
            **state,
            "agents_server_sessions": {
                remote: {"owner_agent_id": "main", "pending_observation": True},
            },
        },
    )
    assert (
        posttooluse.main(
            json.dumps(
                {
                    "session_id": local,
                    "tool_name": "Bash",
                    "tool_input": {"command": "atk agents wait"},
                    "tool_response": failure,
                }
            )
        )
        == 0
    )
    capsys.readouterr()
    assert session_state.read_state(local)["agents_server_sessions"][remote]["pending_observation"]
