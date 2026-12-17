"""Stopイベントの共通のエントリーポイントの判定順、例外隔離および応答集約を検証する。"""

import importlib
import json
import pathlib

import pytest

from agent_toolkit._agents_server import delegation_ownership
from agent_toolkit._common import completion_exit, registry_index, session_registry, session_state
from agent_toolkit._common.send_to_user import COMPLETION_ENDING
from agent_toolkit._hooks import agents_server_session_advisor, clock_claims, notice, stop
from agent_toolkit._hooks import background_tasks as _background_tasks
from agent_toolkit._hooks import transcript_scan as _transcript_scan
from agent_toolkit._testing.helpers import _write_transcript, repl_send_to_user_entries
from agent_toolkit._testing.pretooluse_support import _run_hook_in_process

_HOOKS_PATH = pathlib.Path(__file__).resolve().parents[2] / "hooks" / "hooks.json"


def _replace_checks(monkeypatch: pytest.MonkeyPatch, results: dict[str, tuple[str, str]]) -> None:
    for module_name, result in results.items():
        module = importlib.import_module(f"agent_toolkit._hooks.{module_name}")
        monkeypatch.setattr(module, "evaluate", lambda _payload, result=result, **kwargs: result)


def _state_path(directory: pathlib.Path, session_id: str) -> pathlib.Path:
    del directory
    path = session_state.state_path(session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _read_state(directory: pathlib.Path, session_id: str) -> dict:
    return json.loads(_state_path(directory, session_id).read_text(encoding="utf-8"))


def _set_state_directory(monkeypatch: pytest.MonkeyPatch, directory: pathlib.Path) -> None:
    monkeypatch.setenv("TMPDIR", str(directory))
    monkeypatch.setenv("TEMP", str(directory))
    monkeypatch.setenv("TMP", str(directory))


def test_notifications_are_aggregated_without_block(monkeypatch: pytest.MonkeyPatch) -> None:
    _replace_checks(
        monkeypatch,
        {
            "run_skill_report_gate": ("approve", ""),
            "agents_server_session_advisor": ("notify", "通知1"),
            "permission_denial_notice": ("notify", "通知2"),
        },
    )

    assert stop.evaluate("{}") == {
        "hookSpecificOutput": {
            "hookEventName": "Stop",
            "additionalContext": "通知1\n\n通知2",
        }
    }


def test_all_approve_returns_empty_object(monkeypatch: pytest.MonkeyPatch) -> None:
    _replace_checks(monkeypatch, {name: ("approve", "") for name in stop.CHECK_MODULE_NAMES})

    assert not stop.evaluate("{}")


@pytest.fixture
def bell_ready(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    _set_state_directory(monkeypatch, tmp_path)
    monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_CLAUDE_STOP_BELL", raising=False)
    _replace_checks(monkeypatch, dict.fromkeys(stop.CHECK_MODULE_NAMES, ("approve", "")))


@pytest.mark.usefixtures("bell_ready")
@pytest.mark.parametrize(
    ("decision", "body", "expected"),
    [
        ("approve", "", {"terminalSequence": "\a"}),
        (
            "notify",
            "確認を続ける",
            {"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": "確認を続ける"}},
        ),
    ],
)
def test_stop_bell_follows_final_output(monkeypatch, decision, body, expected) -> None:
    _replace_checks(monkeypatch, {"run_skill_report_gate": (decision, body)})
    if decision != "approve":
        monkeypatch.setattr(stop, "pending_async_status", lambda *_args, **_kwargs: pytest.fail("不要な背景判定"))
    assert stop.evaluate(json.dumps({"session_id": "bell-after-continuing", "stop_hook_active": True})) == expected


@pytest.mark.usefixtures("bell_ready")
@pytest.mark.parametrize(
    "payload",
    [
        "malformed",
        '{"session_id": ""}',
        '{"session_id": "codex-bell", "turn_id": "turn"}',
        '{"session_id": "agy-bell", "runtime": "agy"}',
    ],
)
def test_stop_bell_skips_non_claude_or_unusable_payload(monkeypatch, payload) -> None:
    monkeypatch.setattr(stop, "pending_async_status", lambda *_args, **_kwargs: pytest.fail("不要な背景判定"))
    assert "terminalSequence" not in stop.evaluate(payload)


@pytest.mark.usefixtures("bell_ready")
def test_stop_bell_waits_for_background_tasks_and_observation_without_transcript() -> None:
    session_id = "bell-background"
    payload = {"session_id": session_id, "background_tasks": [{"type": "subagent", "id": "child"}]}
    assert not stop.evaluate(json.dumps(payload))

    payload["background_tasks"] = []
    session_state.update_state(
        session_id,
        lambda state: {
            **state,
            "agents_server_sessions": {"child": {"status": "completed", "owner_agent_id": "main", "pending_observation": True}},
        },
    )
    assert not stop.evaluate(json.dumps(payload))

    session_state.update_state(session_id, lambda state: {**state, "agents_server_sessions": {}})
    assert stop.evaluate(json.dumps(payload)) == {"terminalSequence": "\a"}


@pytest.mark.usefixtures("bell_ready")
def test_stop_bell_waits_for_transcript_async_work(tmp_path: pathlib.Path) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            {
                "type": "assistant",
                "message": {"stop_reason": "end_turn", "content": [{"type": "tool_use", "name": "Agent"}]},
            }
        ],
    )
    assert not stop.evaluate(json.dumps({"session_id": "bell-async", "transcript_path": str(transcript)}))


def _publish_delegation(session_id: str, launcher: str, state: session_registry.PublicationState) -> None:
    session_registry.publish(session_id, state=state, engine="claude", launcher_session_id=launcher)


@pytest.mark.usefixtures("bell_ready")
def test_stop_bell_waits_for_session_crons() -> None:
    payload = {"session_id": "bell-cron", "session_crons": [{"id": "cron-1"}]}
    assert not stop.evaluate(json.dumps(payload))

    payload["session_crons"] = []
    assert stop.evaluate(json.dumps(payload)) == {"terminalSequence": "\a"}


@pytest.mark.usefixtures("bell_ready")
@pytest.mark.parametrize(
    ("child", "launcher", "transfer_to", "rings"),
    [
        ("own-child", "bell-owner", None, False),
        ("incoming-child", "previous-owner", "bell-owner", False),
        ("outgoing-child", "bell-owner", "other-owner", True),
        ("unrelated-child", "other-owner", None, True),
    ],
    ids=["own", "incoming", "outgoing", "unrelated"],
)
def test_stop_bell_follows_running_owned_delegations(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, child: str, launcher: str, transfer_to: str | None, rings: bool
) -> None:
    _publish_delegation(child, launcher, session_registry.PublicationState.PENDING_RUNNING)
    if transfer_to is not None:
        assert delegation_ownership.move(child, previous=launcher, successor=transfer_to, source=(launcher, f"{launcher}.json"))
    payload = json.dumps({"session_id": "bell-owner"})
    assert stop.evaluate(payload) == ({"terminalSequence": "\a"} if rings else {})

    _publish_delegation(child, launcher, session_registry.PublicationState.RESULT_COMPLETED)
    assert stop.evaluate(payload) == {"terminalSequence": "\a"}


@pytest.mark.usefixtures("bell_ready")
@pytest.mark.parametrize("failure", ["directory", "record"])
def test_stop_bell_stays_silent_when_delegations_are_unreadable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, failure: str
) -> None:
    if failure == "directory":

        def fail(**_kwargs: object) -> dict[str, list[str]]:
            raise OSError("登録簿を読めない")

        monkeypatch.setattr(registry_index, "delegation_children", fail)
        expected = "登録簿を読めない"
    else:
        _publish_delegation("broken-child", "bell-unreadable", session_registry.PublicationState.PENDING_RUNNING)
        record = session_registry.registry_directory() / "broken-child.json"
        record.write_text(json.dumps({**json.loads(record.read_text(encoding="utf-8")), "version": 0}), encoding="utf-8")
        expected = "委譲先broken-childの登録を読めない"
    assert not stop.evaluate(json.dumps({"session_id": "bell-unreadable"}))
    log = (tmp_path / "claude-agent-toolkit-stop-bell-unreadable.log").read_text(encoding="utf-8")
    assert "stop_bell_error" in log
    assert expected in log


def test_suppressed_notifications_do_not_emit_empty_context(monkeypatch: pytest.MonkeyPatch) -> None:
    _replace_checks(monkeypatch, {name: ("approve", "") for name in stop.CHECK_MODULE_NAMES})
    _replace_checks(monkeypatch, {"permission_denial_notice": ("notify", "")})
    assert not stop.evaluate("{}")


def test_exception_isolated_per_check(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path) -> None:
    _replace_checks(monkeypatch, {name: ("approve", "") for name in stop.CHECK_MODULE_NAMES})
    run_skill_report_gate = importlib.import_module("agent_toolkit._hooks.run_skill_report_gate")

    def raise_error(_payload: str) -> tuple[str, str]:
        raise RuntimeError("故障")

    monkeypatch.setattr(run_skill_report_gate, "evaluate", raise_error)

    _set_state_directory(monkeypatch, tmp_path)
    assert stop.evaluate('{"session_id":"check-failure"}') == {"terminalSequence": "\a"}
    assert not capsys.readouterr().err
    assert "故障" in (tmp_path / "claude-agent-toolkit-stop-check-failure.log").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("stop_hook_active", "delegated"),
    [(False, False), (True, False), (False, True)],
    ids=["main", "stop-hook-active", "delegated"],
)
def test_queued_notifications_warn_without_discarding_answer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    stop_hook_active: bool,
    delegated: bool,
) -> None:
    _set_state_directory(monkeypatch, tmp_path)
    if delegated:
        monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    else:
        monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    _replace_checks(monkeypatch, {"user_response_advisor": ("notify_user", "ユーザー宛て通知")})
    _background_tasks._PENDING_ASYNC_WORK_CACHE.clear()
    _transcript_scan._TRANSCRIPT_ENTRIES_CACHE.clear()
    output_file = str(tmp_path / "tasks" / "b6n4gipz5.output")
    notification = (
        f"<task-notification>\n<task-id>b6n4gipz5</task-id>\n<output-file>{output_file}</output-file>\n"
        "<status>completed</status>\n</task-notification>"
    )
    transcript = _write_transcript(
        tmp_path,
        [
            {"type": "assistant", "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "…"}]}},
            {"type": "queue-operation", "operation": "enqueue", "content": notification},
        ],
    )
    session_id = "afc6416d-24b0-4d45-8601-c58982ee932b"
    payload = {
        "hook_event_name": "Stop",
        "session_id": session_id,
        "transcript_path": str(transcript),
        "stop_hook_active": stop_hook_active,
        "background_tasks": [],
    }

    unsent = stop.evaluate(json.dumps(payload))
    assert output_file in notice.output_text(unsent)
    assert not session_state.read_state(session_id).get("queued_notification_notified_ids")

    delivered = _run_hook_in_process("stop", payload)
    assert delivered.returncode == 0
    response = json.loads(delivered.stdout)
    assert response["systemMessage"] == "ユーザー宛て通知"
    assert "decision" not in response and "continue" not in response
    assert output_file in notice.output_text(response)

    repeated = _run_hook_in_process("stop", payload)
    assert repeated.returncode == 0
    response = json.loads(repeated.stdout)
    assert response["systemMessage"] == "ユーザー宛て通知"
    assert "decision" not in response and "continue" not in response
    assert output_file not in notice.output_text(response)


def test_stop_checks_pending_delegation_before_plain_completion(monkeypatch):
    monkeypatch.setattr(agents_server_session_advisor, "outstanding_before_completion", lambda *_: "未回収の担当がいる。")
    body = "## 作業完了報告\n検証を終えた。\n\n" + COMPLETION_ENDING
    result = stop.evaluate(json.dumps({"session_id": "final-completion", "last_assistant_message": body}))
    assert result["decision"] == "block"
    assert "未回収の担当がいる。" in str(result["reason"])


@pytest.mark.parametrize("broken", ["delegation", "clock"])
def test_public_stop_allows_report_without_fixed_ending_even_if_observation_fails(monkeypatch, broken):
    def unavailable(*_args):
        raise PermissionError("試験用の参照障害")

    if broken == "delegation":
        monkeypatch.setattr(agents_server_session_advisor, "outstanding_before_completion", unavailable)
    else:
        monkeypatch.setattr(clock_claims, "warning", unavailable)
    result = _run_hook_in_process(
        "stop",
        {
            "hook_event_name": "Stop",
            "session_id": "final-completion",
            "last_assistant_message": "## 作業完了報告\n検証を終えた。",
        },
    )
    assert result.returncode == 0 and not result.stderr
    response = json.loads(result.stdout or "{}")
    assert "decision" not in response and "continue" not in response


@pytest.mark.parametrize("ending", ["", COMPLETION_ENDING, COMPLETION_ENDING.removesuffix("。") + "\n"])
def test_stop_warns_without_blocking_when_plain_completion_lacks_fixed_ending(monkeypatch, ending):
    monkeypatch.setattr(agents_server_session_advisor, "outstanding_before_completion", lambda *_: None)
    body = "## 作業完了報告\n検証を終えた。\n\n" + ending
    result = stop.evaluate(json.dumps({"session_id": "final-completion", "last_assistant_message": body}))
    assert "decision" not in result
    context = str(result.get("hookSpecificOutput", ""))
    assert ("固定文" in context) is (ending == "")


def test_stop_warns_about_unverified_clock_claim_in_plain_completion():
    body = "## 作業完了報告\ndateで確認: 17時48分\n\n" + COMPLETION_ENDING
    result = stop.evaluate(json.dumps({"session_id": "final-completion", "last_assistant_message": body}))
    assert "decision" not in result
    output = result["hookSpecificOutput"]
    assert isinstance(output, dict)
    assert "対応する日時取得結果を確認できない" in output["additionalContext"]


@pytest.mark.parametrize(
    ("case", "approved"),
    [
        ("clear", True),
        ("background", False),
        ("crons", False),
        ("unrelated", False),
        ("repl", True),
        ("repl-error", False),
        ("repl-body-ref", True),
        ("repl-body-ref-unrecorded", False),
    ],
)
def test_stop_completion_exit_verdict(case, approved, monkeypatch, tmp_path):
    _set_state_directory(monkeypatch, tmp_path)
    launch = "a" * 32
    monkeypatch.setenv(completion_exit.LAUNCH_ENV, launch)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    _replace_checks(
        monkeypatch, {name: ("approve", "") for name in stop.CHECK_MODULE_NAMES if name != "completion_report_gate"}
    )
    state = completion_exit.state_path(launch, root=tmp_path)
    assert state is not None
    state.parent.mkdir()
    completion_exit.write_state(state, {"session": "stop-completion", "call": "call-a", "status": "requested"})
    transcript = _write_transcript(
        tmp_path,
        [
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "call-a",
                            "name": "mcp__plugin_agent-toolkit_agents_server__send_to_user",
                            "input": {"kind": "completion", "message": "完了しました。"},
                        }
                    ]
                },
            },
            {
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "call-a" if case != "unrelated" else "call-b",
                            "content": '{"ok":true}',
                        }
                    ]
                },
            },
        ],
    )
    if case.startswith("repl"):
        args = (
            {"kind": "completion", "body_ref": "draft"}
            if case.startswith("repl-body-ref")
            else {
                "kind": "completion",
                "message": "完了しました。",
            }
        )
        entries = repl_send_to_user_entries("call-a", args, ok=case != "repl-error")
        if case.startswith("repl-body-ref"):
            entries[-1]["toolUseResult"] = json.dumps({"ok": True, "id": "b" * 32})
        if case == "repl-body-ref":
            assert completion_exit.save_receipt("stop-completion", "b" * 32, "最新の報告。", root=tmp_path)
        transcript = _write_transcript(tmp_path, entries)
    result = stop.evaluate(
        json.dumps(
            {
                "session_id": "stop-completion",
                "transcript_path": str(transcript),
                "last_assistant_message": "…",
                "background_tasks": [{"id": "held", "type": "local_bash", "status": "running"}] if case == "background" else [],
                "session_crons": [{"id": "c1", "schedule": "*/30 * * * *", "recurring": True, "prompt": "p"}]
                if case == "crons"
                else [],
            }
        )
    )
    assert completion_exit.read_state(state).get("status") == ("approved" if approved else None)
    assert (stop.SESSION_CRONS_NOTICE in str(result.get("systemMessage"))) == (case == "crons")
    assert (stop.SESSION_CRONS_NOTICE in str(result.get("hookSpecificOutput"))) == (case == "crons")


@pytest.mark.parametrize(("ok", "expected"), [(True, "完了しました。"), (False, None)])
def test_completion_report_text_accepts_repl_delivery(ok, expected, tmp_path):
    session = "repl-report"
    record = tmp_path / "projects" / "repo" / f"{session}.jsonl"
    record.parent.mkdir(parents=True)
    entries = repl_send_to_user_entries("call-a", {"kind": "completion", "message": "完了しました。"}, ok=ok)
    record.write_text("".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8")

    state = {"session": session, "call": "call-a", "status": "exiting"}
    if expected is not None:
        expected += "\n\n以上で、このセッションの作業は全て終わった。"
    assert completion_exit.report_text(state, root=tmp_path) == expected


@pytest.mark.parametrize(("reserved", "expected_decision"), [(True, None), (False, "block")])
def test_stop_pipeline_passes_compaction_reservation_with_pending_correction(
    tmp_path, monkeypatch, reserved, expected_decision
):
    from agent_toolkit._atk import managed_temp
    from agent_toolkit._hooks import work_contract

    session_id = "stop-compact-reserve"
    contract = managed_temp.resolve_session_temp(session_id) / work_contract.RECORD_NAME
    contract.write_text(
        "# 作業契約\n\n## 目的\n\n確認する\n\n## 完遂事項\n\n- 未処理の是正: 確認する\n\n## 守る制約\n\n- 制約\n",
        encoding="utf-8",
    )
    entries = (
        [
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "compact-1",
                            "name": "mcp__plugin_agent-toolkit_agents_server__compact_conversation",
                            "input": {"resume": True},
                        }
                    ]
                },
            }
        ]
        if reserved
        else []
    )
    transcript = _write_transcript(tmp_path, entries)
    _replace_checks(
        monkeypatch,
        {
            name: ("approve", "")
            for name in stop.CHECK_MODULE_NAMES
            if name not in ("completion_report_gate", "completion_exit_gate")
        },
    )
    result = stop.evaluate(
        json.dumps(
            {
                "session_id": session_id,
                "transcript_path": str(transcript),
                "last_assistant_message": "会話を圧縮して続けます。",
            }
        )
    )
    assert result.get("decision") == expected_decision
