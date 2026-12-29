import json
import pathlib

import pytest

from agent_toolkit._agents_server import continuation_wait, runner_wait, shared_layout, shared_roots
from agent_toolkit._atk.loop_state import orchestrator_identity, state_file
from agent_toolkit._common import (
    agents_db,
    agents_replacement,
    completion_exit,
    delegated_session,
    session_registry,
    session_state,
    task_documents,
)
from agent_toolkit._common.file_lock import acquire_lock, release_lock
from agent_toolkit._hooks import agents_server_observations, notice, permission_denial_notice, stop
from agent_toolkit._hooks import agents_server_session_advisor as advisor
from agent_toolkit._testing import agent_rows
from agent_toolkit._testing.pretooluse_support import _run_hook_in_process

_OWNER = "owner"
_CHILD = "a2-child"
_WARNING_BODY = "起動した担当に、結果を受け取っていないものがある。"


@pytest.fixture(autouse=True)
def _conversation(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (*delegated_session.CURRENT_CONVERSATION_ENVS, agents_db.AGENT_ENV):
        monkeypatch.delenv(name, raising=False)
    for name in (delegated_session.DELEGATED_SESSION_ENV, delegated_session.OWNER_SESSION_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", _OWNER)


@pytest.fixture(name="only_advisor")
def _only_advisor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stop, "CHECK_MODULE_NAMES", ("agents_server_session_advisor",))


def _stop(**payload: object) -> str:
    result = _run_hook_in_process("stop", {"session_id": _OWNER, **payload})
    assert result.returncode == 0 and not result.stderr
    output = json.loads(result.stdout)
    assert "decision" not in output
    specific = output.get("hookSpecificOutput", {})
    assert not specific or specific["hookEventName"] == "Stop"
    return specific.get("additionalContext", "")


def _lock_path(writer: str = "root.json") -> pathlib.Path:
    path = shared_layout.status_directory(_OWNER) / "wait-locks" / f"{writer}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("途中の待機中: otherという説明。\n\n待機中: child", {"child"}),
        ("待機中: child\n説明", {"child"}),
        ("説明\n```text\n待機中: child\n```", {"child"}),
        ("説明\n待機中: child\n```text\n待機中: other\n```", {"child"}),
        ("実装完了\n待機中: child", {"child"}),
        ("状態: completed\n結果: 完了", set()),
    ],
)
def test_stop_wait_suppresses_only_declared_ids(message, expected):
    assert advisor._declared_waiting_target_ids(message) == expected


@pytest.mark.parametrize("host_fields", [{}, {"turn_id": "turn-1"}, {"runtime": "agy"}])
def test_unobserved_stop_advice_matches_host(host_fields):
    agent_rows.start(_CHILD, _OWNER)
    decision, warning = advisor.evaluate(json.dumps({"session_id": _OWNER, **host_fields}))
    assert decision == "notify"
    assert "`atk agents kill <session_id> --stop`" in warning
    if host_fields:
        assert "実行ホストの`atk agents wait`" in warning
        assert "バックグラウンド起動" not in warning
    else:
        assert (
            "引数なしの `atk agents wait` を単独でバックグラウンド起動し、起動を確認してからターンを終えてください" in warning
        )
        assert "バックグラウンド実行が使えないなら同じターンでフォアグラウンド回収してください" in warning


@pytest.mark.parametrize(
    ("session_id", "running", "warned"),
    [("orchestrator", True, False), ("orchestrator", False, True), ("lane", True, True)],
)
def test_the_orchestrator_is_not_asked_to_wait_for_ends_the_supervisor_delivers(monkeypatch, session_id, running, warned):
    directory = orchestrator_identity.supervisor_directory()
    directory.mkdir(parents=True)
    (directory / state_file.NAME).write_text(
        json.dumps({"supervisor_id": "supervisor", "orchestrator": "orchestrator"}), encoding="utf-8"
    )
    monkeypatch.setattr(state_file, "is_running", lambda _directory: running)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session_id)
    agent_rows.start(_CHILD, session_id)
    decision, _warning = advisor.evaluate(json.dumps({"session_id": session_id}))
    assert (decision == "notify") is warned
    assert (_CHILD in advisor.compact_wait_notice(session_id)) is warned


def test_a_just_started_orchestrator_is_recognized_by_its_agent_id(monkeypatch):
    seen = []
    monkeypatch.setenv(agents_db.AGENT_ENV, "a2-next")
    monkeypatch.setattr(
        orchestrator_identity, "ends_are_delivered", lambda session, agent=None: seen.append((session, agent)) or True
    )
    agent_rows.start("a2-next", "supervisor")
    agent_rows.start(_CHILD, "new", parent_id="a2-next")
    assert agents_server_observations.pending_agents("new") == [_CHILD]
    assert advisor.evaluate(json.dumps({"session_id": "new"}))[0] != "notify"
    assert advisor.compact_wait_notice("new") == ""
    assert set(seen) == {("new", "a2-next")}


@pytest.mark.usefixtures("only_advisor")
def test_stop_names_every_agent_left_without_its_result_once() -> None:
    agent_rows.start("a2-second", _OWNER)
    agent_rows.start("a2-first", _OWNER)
    agent_rows.finish("a2-first")
    agent_rows.start("a2-foreign", "another")

    shown = _stop()

    assert _WARNING_BODY in shown and "担当: a2-first, a2-second" in shown
    assert "a2-foreign" not in shown
    assert not _stop()


@pytest.mark.usefixtures("only_advisor")
def test_a_replaced_agent_is_told_of_children_started_before_and_after_the_replacement(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(agents_db.AGENT_ENV, "a2-parent")
    agent_rows.start("a2-parent", "upstream")
    agent_rows.start("a2-before", "former-conversation", parent_id="a2-parent")
    agent_rows.start("a2-after", _OWNER, parent_id="a2-parent")
    agent_rows.finish("a2-before")

    assert "担当: a2-after, a2-before" in _stop()


@pytest.mark.usefixtures("only_advisor")
@pytest.mark.parametrize("intermediate_stop", [False, True])
def test_a_followup_after_the_receipt_is_announced_again(intermediate_stop: bool) -> None:
    agent_rows.start(_CHILD, _OWNER)
    assert _WARNING_BODY in _stop()
    agent_rows.finish(_CHILD)
    assert not _stop(), "同じ依頼の終わりだけでは、もう一度は出さない"
    agent_rows.receive(_CHILD)
    if intermediate_stop:
        assert not _stop()
    agent_rows.send(_CHILD)
    assert _WARNING_BODY in _stop()
    assert not _stop()


@pytest.mark.usefixtures("only_advisor")
def test_an_agent_whose_result_is_discarded_or_received_is_not_announced() -> None:
    assert not _stop()
    agent_rows.start("a2-discarded", _OWNER)
    with agents_db.connect() as connection:
        agents_db.finish_turn(connection, "a2-discarded", turn_seq=1, row={"turn_seq": 1}, result=None, state="closed")
    agent_rows.start("a2-received", _OWNER)
    agent_rows.finish("a2-received")
    agent_rows.receive("a2-received")
    assert not _stop()


@pytest.mark.usefixtures("only_advisor")
def test_a_new_agent_is_announced_with_the_one_already_announced() -> None:
    agent_rows.start(_CHILD, _OWNER)
    assert _WARNING_BODY in _stop()
    agent_rows.start("a2-next", _OWNER)
    assert f"担当: {_CHILD}, a2-next" in _stop()


@pytest.mark.usefixtures("only_advisor")
@pytest.mark.parametrize("held_by", ["root.json", "another.json", None])
def test_only_the_wait_of_this_conversation_silences_the_notice(held_by: str | None) -> None:
    agent_rows.start(_CHILD, _OWNER)
    _lock_path().touch()
    if held_by is None:
        assert _WARNING_BODY in _stop()
        return
    with _lock_path(held_by).open("a+b") as lock_file:
        acquire_lock(lock_file, blocking=False)
        try:
            assert bool(_stop()) is (held_by != "root.json")
            compacted = advisor.compact_wait_notice(_OWNER)
            assert ("待機の再開が必要" in compacted) is (held_by != "root.json")
        finally:
            release_lock(lock_file)
    assert (_WARNING_BODY in _stop()) is (held_by == "root.json")


@pytest.mark.usefixtures("only_advisor")
@pytest.mark.parametrize(
    ("payload", "silent"),
    [
        ({"background_tasks": [{"type": "subagent", "id": "sub"}]}, True),
        ({"background_tasks": [{"type": "subagent", "id": "sub", "status": "running"}]}, True),
        ({"background_tasks": [{"type": "subagent", "id": "sub", "status": "completed"}]}, False),
        ({"background_tasks": [{"type": "shell", "id": "sh", "status": "running"}]}, False),
        ({"agent_id": "child-1"}, True),
    ],
)
def test_only_the_conversation_without_a_running_subagent_is_told(payload: dict[str, object], silent: bool) -> None:
    agent_rows.start(_CHILD, _OWNER)
    assert (_stop(**payload) == "") is silent
    assert (_WARNING_BODY in _stop(background_tasks=[])) is silent


@pytest.mark.usefixtures("only_advisor")
@pytest.mark.parametrize("exemption", ["lock", "declaration", "active-stop"])
def test_temporary_stop_exemption_preserves_delivered_fingerprint(monkeypatch, exemption):
    agent_rows.start(_CHILD, _OWNER)
    assert _WARNING_BODY in _stop()
    fingerprints = dict(session_state.read_state(_OWNER)["notice_fingerprints"])
    payload: dict[str, object] = {}
    if exemption == "lock":
        monkeypatch.setattr(agents_server_observations, "waits_for_agents", lambda: True)
    elif exemption == "declaration":
        monkeypatch.setenv(delegated_session.DELEGATED_SESSION_ENV, "1")
        payload["last_assistant_message"] = f"待機中: {_CHILD}"
    else:
        payload["stop_hook_active"] = True
    assert not _stop(**payload)
    assert session_state.read_state(_OWNER)["notice_fingerprints"] == fingerprints
    monkeypatch.undo()
    monkeypatch.setattr(stop, "CHECK_MODULE_NAMES", ("agents_server_session_advisor",))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", _OWNER)
    assert not _stop()


@pytest.mark.usefixtures("only_advisor")
@pytest.mark.parametrize(
    ("message", "delegated", "silent"),
    [
        (f"待機中: {_CHILD}", True, True),
        (f"待機中: {_CHILD}", False, False),
        (f"待機中: {_CHILD}-2", True, False),
        ("実装完了\n検証結果: 終了コード0、警告なし", True, False),
    ],
    ids=["delegate", "without-continuation-owner", "another-agent", "without-declaration"],
)
def test_only_the_declared_wait_of_a_delegate_silences_the_notice(monkeypatch, message, delegated, silent) -> None:
    if delegated:
        monkeypatch.setenv(delegated_session.DELEGATED_SESSION_ENV, "1")
    agent_rows.start(_CHILD, _OWNER)
    shown = _stop(last_assistant_message=message)
    assert (shown == "") is silent
    assert (f"担当: {_CHILD}" in shown) is not silent


def test_malformed_payload_allows_stop() -> None:
    assert advisor.evaluate("not-json") == ("approve", "")


@pytest.mark.parametrize("completion", [False, True])
def test_an_unreadable_agent_database_keeps_the_other_stop_output(monkeypatch, tmp_path, completion) -> None:
    monkeypatch.setattr(stop, "CHECK_MODULE_NAMES", ("agents_server_session_advisor", "permission_denial_notice"))
    other = ("approve", "") if completion else ("notify", "ほかの案内")
    monkeypatch.setattr(permission_denial_notice, "evaluate", lambda _payload: other)
    agent_rows.start(_CHILD, _OWNER)
    agents_db.database_path().write_bytes(b"broken" * 1000)
    logged: list[tuple[str, dict]] = []
    monkeypatch.setattr(stop, "append_stop_log", lambda _session, kind, context, **_kw: logged.append((kind, context)))
    payload: dict[str, object] = {}
    if completion:
        monkeypatch.setenv(completion_exit.LAUNCH_ENV, "launch")
        path = tmp_path / "completion.json"
        monkeypatch.setattr(completion_exit, "state_path", lambda _launch: path)
        monkeypatch.setattr(completion_exit, "current_reports", lambda _entries, *, session: {"call"})
        completion_exit.write_state(path, {"session": _OWNER, "status": "requested", "call": "call"})
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text("", encoding="utf-8")
        payload["transcript_path"] = str(transcript)
    assert _stop(**payload) == ("" if completion else "ほかの案内")
    assert {"check_error"} | ({"completion_exit_error"} if completion else set()) <= {kind for kind, _context in logged}


@pytest.mark.parametrize(
    ("command", "observed"),
    [
        ("atk agents wait", True),
        ("timeout 60 atk agents wait", True),
        (
            "uv run --project /plugin/agent-toolkit --locked --no-default-groups "
            "/plugin/agent-toolkit/agent_toolkit/atk.py agents wait",
            True,
        ),
        ("A=/plugin/agent-toolkit/scripts/atk; $A agents wait", True),
        ("A=/plugin/agent-toolkit/scripts/atk; $A agents wait > /managed-temp/wait.out 2>&1", True),
        ('A=/plugin/agent-toolkit/scripts/atk\n"${A}" agents wait', True),
        ("$A agents wait", False),
        ("A=$(command -v atk); $A agents wait", False),
        ('A="/plugin/agent toolkit/atk"; $A agents wait', False),
        ("A=/plugin/agent-toolkit/scripts/atk; env -u PYTHONPATH $A agents wait > /managed-temp/wait.out 2>&1", True),
        ("env -u PYTHONPATH -u UV_PYTHON /plugin/agent-toolkit/scripts/atk agents wait", True),
        ("env --unset=PYTHONPATH /plugin/agent-toolkit/scripts/atk agents wait", True),
        ("env -Z /plugin/agent-toolkit/scripts/atk agents wait", False),
        ("env -S 'rm -rf x' /plugin/agent-toolkit/scripts/atk agents wait", False),
        ("env --split-string='rm -rf x' /plugin/agent-toolkit/scripts/atk agents wait", False),
        ("printf '%s' 'atk agents-wait --timeout=1'", False),
        ("atk agents wait -h", False),
        ("atk agents wait --help", False),
        (None, False),
    ],
)
def test_the_wait_command_is_recognized_through_its_launch_forms(command: str | None, observed: bool) -> None:
    assert agents_server_observations.runs_agents_wait(command) is observed


def test_recovered_results_only_warn_for_child_still_awaiting_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    path = task_documents.require_role_document(pathlib.Path(__file__).resolve().parents[2], "exec")

    def resolve(identifier, **_kwargs):
        seq = 2 if identifier == "answered" else 1
        head = (
            "取り込み完了"
            if identifier == "finished"
            else "続行できない区分: owner_input\n続行できない理由: 統合先の選択が要る"
        )
        launch = session_registry.LaunchInfo(prompt=task_documents.task_prompt_header(path), final_responses=((1, head),))
        return session_registry.SessionResolution(
            session_registry.Resolution.TERMINAL,
            session_registry.ResumeInfo(
                "claude",
                ".",
                None,
                None,
                None,
                "delegate",
                seq,
                "completed",
                launch,
                session_updated_at="2026-11-22T00:00:00+00:00",
            ),
        )

    monkeypatch.setattr(session_registry, "resolve", resolve)
    monkeypatch.setattr(continuation_wait.result_projection, "elapsed_seconds", lambda _: 42)
    monkeypatch.setattr(
        agents_server_observations, "receivable_agents", lambda _: dict.fromkeys(("answered", "awaiting", "finished"), False)
    )
    monkeypatch.setattr(advisor, "_notice", lambda item, **_kwargs: item.body)

    assert continuation_wait.continuation_wait_seconds("answered") is None
    assert continuation_wait.continuation_wait_seconds("awaiting") == 42
    assert continuation_wait.continuation_wait_seconds("finished") is None
    decision, body = advisor.evaluate(json.dumps({"session_id": "owner"}))
    assert decision == "notify"
    assert body == "応答待ち: awaiting（返却から 42 秒）"


def test_stop_delivers_reply_notice_once_per_return(monkeypatch):
    turn_seq = 1
    monkeypatch.setattr(advisor, "continuation_wait_snapshot", lambda agent: (turn_seq, 42) if agent == "awaiting" else None)
    monkeypatch.setattr(agents_server_observations, "receivable_agents", lambda _: {"awaiting": False, "discarded": False})
    payload = json.dumps({"session_id": _OWNER})

    first = advisor.evaluate(payload)
    assert first[0] == "notify" and "応答待ち: awaiting（返却から 42 秒）" in first[1]
    assert "discarded" not in first[1]
    assert advisor.evaluate(payload) == first
    notice.record_delivery(first[1])
    assert advisor.evaluate(payload) == ("approve", "")
    assert "awaiting" in advisor.compact_wait_notice(_OWNER)
    turn_seq = 2
    assert advisor.evaluate(payload) == first


@pytest.mark.parametrize("by_replacement", [True, False])
@pytest.mark.parametrize("left", ["running", "result", "reply"])
def test_runner_agent_received_by_another_conversation_is_not_pending(
    monkeypatch: pytest.MonkeyPatch, by_replacement: bool, left: str
) -> None:
    monkeypatch.setattr(advisor, "_notice", lambda item, **_kwargs: item.body)
    monkeypatch.setattr(advisor, "read_state", lambda _: {})
    if left == "reply":
        monkeypatch.setattr(advisor, "continuation_wait_snapshot", lambda _: (1, 42))

    def receivers() -> list[str]:
        found = []
        for conversation in ("before", "after"):
            identity = shared_roots.StatusFileIdentity(conversation, "root.json", None)
            monkeypatch.setattr(shared_roots, "resolve_wait_identity", lambda *_, identity=identity: identity)
            decision, _ = advisor.evaluate(json.dumps({"session_id": conversation}))
            waits = runner_wait.targets(conversation, "root.json", conversation) != []
            assert (agents_server_observations.pending_agents(conversation) == [_CHILD]) is waits
            if decision == "notify":
                found.append(conversation)
        return found

    agent_rows.start(_CHILD, "before")
    with agents_db.connect() as connection:
        opening = agents_db.opening_request(connection, _CHILD)
        assert opening is not None
        assert receivers() == ["before"]
        result = {"status": "completed"} if left == "result" else None
        agents_db.update(connection, _CHILD, resume={})
        agents_db.finish_turn(connection, _CHILD, turn_seq=1, row={"turn_seq": 1}, result=result, answers={opening: {}})
        assert receivers() == ([] if left == "running" else ["before"])
        if by_replacement:
            replacement = agents_replacement.request_replacement(
                connection,
                _CHILD,
                {},
                owner_root="after",
                owner_writer="root.json",
                launcher="after",
                parent_id=None,
                caller=None,
                plugin_root="/plugin",
            )
            assert replacement is not None
            agents_db.answer(connection, replacement, {})
        else:
            agents_db.take_over(
                connection,
                ["before"],
                owner_root="after",
                owner_writer="root.json",
                launcher="after",
                parent_id=None,
            )
        if left == "running":
            agents_db.update(connection, _CHILD, state="active")
        assert receivers() == ["after"]


@pytest.mark.parametrize("finish", ["notification", "attachment", "stop"])
def test_background_wait_covers_the_gap_before_lock_acquisition(finish: str) -> None:
    agent_rows.start(_CHILD, _OWNER)
    payload = {"session_id": _OWNER}
    call = {
        "type": "tool_use",
        "name": "Bash",
        "id": "call",
        "input": {"command": "atk agents wait", "run_in_background": True},
    }
    entries: list[dict] = [{"type": "assistant", "message": {"content": [call]}}]
    assert advisor.stop_advice(payload, entries)[0] == [_CHILD]
    result = {"type": "tool_result", "tool_use_id": "call"}
    entries.append({"type": "user", "message": {"content": [result]}, "toolUseResult": {"backgroundTaskId": "job"}})
    assert advisor.stop_advice({"session_id": "other"}, [{**e, "sessionId": _OWNER} for e in entries])[0] == [_CHILD]
    assert advisor.stop_advice(payload, entries)[2] is None
    notice = "<task-notification><task-id>job</task-id></task-notification>"
    if finish == "stop":
        entries.append(
            {
                "type": "user",
                "message": {"content": [{"type": "tool_result", "tool_use_id": "stop"}]},
                "toolUseResult": {"task_id": "job", "message": "Successfully stopped task job"},
            }
        )
    elif finish == "attachment":
        entries.append({"type": "attachment", "attachment": {"commandMode": "task-notification", "prompt": notice}})
    else:
        entries.append({"type": "user", "message": {"content": notice}})
    assert advisor.stop_advice(payload, entries)[0] == [_CHILD]


def test_runner_can_wait_for_all_children_without_starting_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(delegated_session.DELEGATED_SESSION_ENV, "1")
    monkeypatch.setenv(agents_db.AGENT_ENV, "a2-parent")
    agent_rows.start(_CHILD, _OWNER, parent_id="a2-parent")
    for message in (_stop(), advisor.compact_wait_notice(_OWNER)):
        assert f"待機中: {_CHILD}" in message and message.count(_CHILD) == 1


@pytest.mark.usefixtures("only_advisor")
@pytest.mark.parametrize(
    ("message", "delegated", "warned"),
    [
        ("続行できない区分: context_handoff\n続行できない理由: 残りは検証\n引き継ぎ記録: /handoff.md", True, False),
        ("状態: completed\n結果: 完了", True, True),
        ("待機中: a2-another", True, True),
        ("続行できない区分: owner_input\n続行できない理由: 入力待ち", True, True),
        ("続行できない区分: context_handoff\n続行できない理由: 残りは検証", False, True),
    ],
)
def test_a_worker_handing_over_leaves_its_children_to_the_successor(
    monkeypatch: pytest.MonkeyPatch, message: str, delegated: bool, warned: bool
) -> None:
    if delegated:
        monkeypatch.setenv(delegated_session.DELEGATED_SESSION_ENV, "1")
        monkeypatch.setenv(delegated_session.OWNER_SESSION_ENV, "upstream")
    agent_rows.start(_CHILD, _OWNER)
    assert (_WARNING_BODY in _stop(last_assistant_message=message)) is warned
