from typing import Any

import pytest

from pytools._internal import codex_recovery


def _select(recovery: codex_recovery.ConversationRecovery, identifier: str = "thread") -> None:
    recovery.observe_client({"id": 1, "method": "thread/start", "params": {}})
    recovery.observe_server(
        {
            "id": 1,
            "result": {
                "thread": {"id": identifier, "cwd": "/work"},
                "approvalPolicy": "never",
                "sandbox": {"type": "dangerFullAccess"},
            },
        }
    )


def _notify(recovery: codex_recovery.ConversationRecovery, method: str, turn: str = "turn") -> None:
    recovery.observe_server({"method": method, "params": {"threadId": "thread", "turn": {"id": turn}}})


def _assert_conversation(recovery: codex_recovery.ConversationRecovery, expected: codex_recovery.ConversationState) -> None:

    assert recovery.conversation == expected


def test_observed_turn_states_preserve_selection_and_explicit_stop() -> None:
    recovery = codex_recovery.ConversationRecovery()
    initial = recovery.conversation
    assert isinstance(initial, codex_recovery.UnselectedConversation)
    _select(recovery)
    _assert_conversation(recovery, codex_recovery.SelectedConversation("thread", "/work"))
    _notify(recovery, "turn/started")
    original = recovery.conversation
    assert original == codex_recovery.RunningTurn("thread", "/work", "turn")
    _notify(recovery, "turn/completed", "other")
    _assert_conversation(recovery, original)
    _notify(recovery, "turn/completed")
    _assert_conversation(recovery, codex_recovery.CompletedTurn("thread", "/work", "turn"))
    _notify(recovery, "turn/started", "next")
    recovery.observe_client({"method": "turn/interrupt", "params": {"threadId": "thread"}})
    _notify(recovery, "turn/started", "late")
    _notify(recovery, "turn/completed", "next")
    _assert_conversation(recovery, codex_recovery.InterruptedConversation("thread", "/work", "next"))
    assert isinstance(original, codex_recovery.RunningTurn)
    recovery.restore_running_turn(original)
    interrupted = recovery.conversation
    assert interrupted == codex_recovery.InterruptedConversation("thread", "/work", "next")
    recovery.observe_client({"method": "turn/start", "params": {"threadId": "thread"}})
    _notify(recovery, "turn/started", "new")
    _assert_conversation(recovery, codex_recovery.RunningTurn("thread", "/work", "new"))


@pytest.mark.parametrize("stop", ["turn/interrupt", "thread/unsubscribe"])
def test_stop_before_first_turn_requires_new_start(stop: str) -> None:
    recovery = codex_recovery.ConversationRecovery()
    _select(recovery)
    recovery.observe_client({"method": stop, "params": {"threadId": "thread"}})
    _notify(recovery, "turn/started")
    _assert_conversation(recovery, codex_recovery.InterruptedConversation("thread", "/work", None))
    recovery.observe_client({"method": "turn/start", "params": {"threadId": "thread"}})
    assert isinstance(recovery.conversation, codex_recovery.SelectedConversation)
    _notify(recovery, "turn/started")
    assert isinstance(recovery.conversation, codex_recovery.RunningTurn)


@pytest.mark.parametrize(
    ("status", "latest", "writer", "continues"),
    [
        ("inProgress", "turn", "idle", True),
        ("inProgress", "other", "idle", False),
        ("completed", "turn", "idle", False),
        ("failed", "turn", "idle", False),
        ("inProgress", "turn", "active", False),
    ],
)
def test_continuation_checks_original_turn_and_writer(status: str, latest: str, writer: str, continues: bool) -> None:
    recovery = codex_recovery.ConversationRecovery()
    _select(recovery)
    _notify(recovery, "turn/started")
    result = recovery.continuation_parameters(
        {"id": "thread", "cwd": "/work", "status": {"type": writer}}, [{"id": latest, "status": status}]
    )
    assert (result is not None) == continues
    if result is not None:
        assert result["threadId"] == "thread" and result["cwd"] == "/work"
        assert "approvalPolicy" not in result
    if status in {"completed", "failed"}:
        assert isinstance(recovery.conversation, codex_recovery.CompletedTurn)


@pytest.mark.parametrize("thread", [{"id": "other", "cwd": "/work"}, {"id": "thread", "cwd": "/other"}])
def test_continuation_rejects_different_conversation(thread: dict[str, Any]) -> None:
    recovery = codex_recovery.ConversationRecovery()
    _select(recovery)
    _notify(recovery, "turn/started")
    with pytest.raises(RuntimeError, match="一致しない"):
        recovery.continuation_parameters(thread, [{"id": "turn"}])


def test_recovery_rejects_missing_required_fields() -> None:
    recovery = codex_recovery.ConversationRecovery()
    recovery.observe_client({"id": 1, "method": "thread/start", "params": {"model": "gpt-test", "ignored": True}})
    with pytest.raises(ValueError):
        recovery.observe_server({"id": 1, "result": {"thread": {"id": "thread"}, "approvalPolicy": "never"}})

    _select(recovery)
    resumed = recovery.resume_parameters()
    assert resumed["threadId"] == "thread"
    assert resumed["cwd"] == "/work"

    _notify(recovery, "turn/started")
    with pytest.raises(ValueError):
        recovery.continuation_parameters({"id": "thread"}, [{"id": "turn", "status": "inProgress"}])


def test_recovery_uses_fork_destination_only_after_success() -> None:
    recovery = codex_recovery.ConversationRecovery()
    _select(recovery)
    for identifier, ephemeral in [(2, True), (3, False), (4, False)]:
        recovery.observe_client(
            {"id": identifier, "method": "thread/fork", "params": {"threadId": "thread", "ephemeral": ephemeral}}
        )
        assert recovery.thread_id == "thread"
        if identifier == 3:
            recovery.observe_server({"id": identifier, "error": {"code": -32000}})
        else:
            recovery.observe_server({"id": identifier, "result": {"thread": {"id": "fork", "cwd": "/work"}}})
    assert recovery.resume_parameters()["threadId"] == "fork"
    recovery.observe_server({"method": "turn/started", "params": {"threadId": "fork", "turn": {"id": "turn"}}})
    _assert_conversation(recovery, codex_recovery.RunningTurn("fork", "/work", "turn"))


def test_recovery_leaves_changed_permissions_to_codex() -> None:
    recovery = codex_recovery.ConversationRecovery()
    recovery.observe_client(
        {"id": 1, "method": "thread/start", "params": {"approvalPolicy": "never", "sandbox": "danger-full-access"}}
    )
    thread = {"id": "thread", "cwd": "/work"}
    recovery.observe_server(
        {"id": 1, "result": {"thread": thread, "approvalPolicy": "never", "sandbox": {"type": "dangerFullAccess"}}}
    )
    recovery.observe_client(
        {
            "method": "turn/start",
            "params": {"threadId": "thread", "approvalPolicy": "never", "sandboxPolicy": {"type": "dangerFullAccess"}},
        }
    )
    _notify(recovery, "turn/started")
    recovery.observe_client(
        {
            "id": 2,
            "method": "thread/settings/update",
            "params": {"threadId": "thread", "approvalPolicy": "on-request", "sandboxPolicy": {"type": "readOnly"}},
        }
    )
    recovery.observe_server({"id": 2, "result": {}})
    continuation = recovery.continuation_parameters(thread, [{"id": "turn", "status": "interrupted"}])
    assert continuation is not None
    for params in (recovery.resume_parameters(), continuation):
        assert {"approvalPolicy", "approvalsReviewer", "sandbox", "sandboxPolicy", "permissions"}.isdisjoint(params)
