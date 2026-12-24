"""agents_serverの未観測作業を通知するStopフックを検証する。"""

import json
import os
import pathlib
import re

import pytest

from agent_toolkit._agents_server import continuation_wait, runner_wait, shared_roots
from agent_toolkit._atk.loop import orchestrator_identity, state_file
from agent_toolkit._common import agents_db, session_registry, session_state, state_paths, task_documents
from agent_toolkit._common.file_lock import acquire_lock, release_lock
from agent_toolkit._hooks import agents_server_observations, notice, stop
from agent_toolkit._hooks import agents_server_session_advisor as advisor
from agent_toolkit._testing import fork_runner as _fork_runner
from agent_toolkit._testing import stop_check_runner as _stop_check_runner
from agent_toolkit._testing.helpers import _read_state
from agent_toolkit._testing.pretooluse_support import _run_hook_in_process

_HOOK = pathlib.Path(__file__).resolve().parents[1] / "hook.py"
_STOP_CHECK_RUNNER = pathlib.Path(_stop_check_runner.__file__)
# 警告の契約: 未観測の作業が残ることと、実在する観測手段（`atk agents wait`）・破棄手段（`kill`）を次の操作として示すこと。
_WARNING_BODY = "`agents_server`の`session`に、観測を試みていない作業が残っている。"
_NEXT_ACTION_PATTERN = re.compile(r"\n[^\n]*`atk agents wait`[^\n]*`kill\(session_id\)`")


def _environment(state_directory: pathlib.Path) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "TMPDIR": str(state_directory),
            "TEMP": str(state_directory),
            "TMP": str(state_directory),
        }
    )
    return env


def _record_operation(
    state_directory: pathlib.Path,
    local_session_id: str,
    operation: str,
    response: dict[str, object],
    *,
    agent_id: str | None = None,
) -> None:
    remote_session_id = str(response["session_id"])
    tool_input: dict[str, object] = {"session_id": remote_session_id}
    if operation == "start":
        tool_input = {"cwd": str(state_directory), "mode": "explore", "prompt": "委譲する"}
    elif operation == "start_explore":
        tool_input = {"cwd": str(state_directory), "prompt": "委譲する"}
    elif operation == "send_message":
        tool_input["prompt"] = "続行する"
    payload: dict[str, object] = {
        "session_id": local_session_id,
        "hook_event_name": "PostToolUse",
        "tool_name": f"mcp__plugin_agent-toolkit_agents_server__{operation}",
        "tool_input": tool_input,
        "tool_response": {"structuredContent": response},
    }
    if agent_id is not None:
        payload["agent_id"] = agent_id
    result = _fork_runner.run_script(
        _HOOK,
        argv=("posttooluse",),
        input=json.dumps(payload, ensure_ascii=False),
        env=_environment(state_directory),
    )
    assert result.returncode == 0


def _run_stop(
    state_directory: pathlib.Path,
    local_session_id: str,
    *,
    stop_hook_active: bool = False,
    agent_id: str | None = None,
    last_assistant_message: str | None = None,
    delegated: bool = False,
) -> str:
    """指定セッションでStopフックを実行しstdoutを返す。

    `delegated`はagents_serverのClaude委譲先として起動された形態（自動再開で継続を所有する主体がある）を表す。
    """
    payload: dict[str, object] = {"session_id": local_session_id, "stop_hook_active": stop_hook_active}
    if agent_id is not None:
        payload["agent_id"] = agent_id
    if last_assistant_message is not None:
        payload["last_assistant_message"] = last_assistant_message
    environment = _environment(state_directory)
    environment["CLAUDE_CODE_SESSION_ID"] = local_session_id
    for name in ("AGENT_TOOLKIT_DELEGATED_SESSION", "AGENT_TOOLKIT_OWNER_SESSION"):
        environment.pop(name, None)
    if delegated:
        environment["AGENT_TOOLKIT_DELEGATED_SESSION"] = "1"
    result = _fork_runner.run_script(
        _STOP_CHECK_RUNNER,
        argv=("agents_server_session_advisor",),
        input=json.dumps(payload),
        env=environment,
    )
    assert result.returncode == 0
    return result.stdout


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("途中の待機中: otherという説明。\n\n待機中: child", {"child"}),
        ("待機中: child\n説明", {"child"}),
        ("説明\n```text\n待機中: child\n```", {"child"}),
        ("説明\n待機中: child\n```text\n待機中: other\n```", {"child"}),
        ("統合準備完了\n待機中: child", {"child"}),
        ("状態: completed\n結果: 完了", set()),
    ],
)
def test_stop_wait_suppresses_only_declared_ids(message, expected):
    assert advisor._declared_waiting_target_ids(message) == expected


@pytest.mark.parametrize("host_fields", [{}, {"turn_id": "turn-1"}, {"runtime": "agy"}])
def test_unobserved_stop_advice_matches_host(monkeypatch, host_fields):
    monkeypatch.setattr(advisor, "read_state", lambda _: {})
    monkeypatch.setattr(agents_server_observations, "pending_session_ids", lambda *_, **_kwargs: ["child"])
    monkeypatch.setattr(agents_server_observations, "actively_waited_session_ids", lambda _: set())
    decision, warning = advisor.evaluate(json.dumps({"session_id": "local", **host_fields}))
    assert decision == "notify"
    assert "`kill(session_id)`" in warning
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
    """スーパーバイザーが動いている間の今のオーケストレーターにだけ、待機を求めない。  pyfltr: allow-comment"""
    directory = orchestrator_identity.supervisor_directory()
    directory.mkdir(parents=True)
    (directory / state_file.NAME).write_text(
        json.dumps({"supervisor_id": "supervisor", "orchestrator": "orchestrator"}), encoding="utf-8"
    )
    monkeypatch.setattr(state_file, "is_running", lambda _directory: running)
    monkeypatch.setattr(advisor, "read_state", lambda _: {})
    monkeypatch.setattr(agents_server_observations, "pending_session_ids", lambda *_, **_kwargs: ["child"])
    monkeypatch.setattr(agents_server_observations, "actively_waited_session_ids", lambda _: set())
    decision, _warning = advisor.evaluate(json.dumps({"session_id": session_id}))
    assert (decision == "notify") is warned
    assert ("child" in advisor.compact_wait_notice(session_id, "main")) is warned


def test_a_just_started_orchestrator_is_recognized_by_its_agent_id(monkeypatch):
    """スーパーバイザーがまだ記録していない間も、担当のIDで見分ける。  pyfltr: allow-comment"""
    seen = []
    monkeypatch.setenv(agents_db.AGENT_ENV, "a2-next")
    monkeypatch.setattr(
        orchestrator_identity, "ends_are_delivered", lambda session, agent=None: seen.append((session, agent)) or True
    )
    monkeypatch.setattr(advisor, "read_state", lambda _: {})
    monkeypatch.setattr(agents_server_observations, "pending_session_ids", lambda *_, **_kwargs: ["child"])
    assert advisor.evaluate(json.dumps({"session_id": "new"}))[0] != "notify"
    assert advisor.compact_wait_notice("new", "main") == ""
    assert set(seen) == {("new", "a2-next")}


def _record_start(state_directory: pathlib.Path, local_session_id: str, remote_session_id: str) -> None:
    _record_operation(
        state_directory,
        local_session_id,
        "start",
        {"session_id": remote_session_id, "status": "running"},
    )


def _record_running_wait(state_directory: pathlib.Path, local_session_id: str, remote_session_id: str) -> None:
    del remote_session_id
    _record_bash(state_directory, local_session_id, "atk agents wait")


def _record_send_message(state_directory: pathlib.Path, local_session_id: str, remote_session_id: str) -> None:
    _record_operation(
        state_directory,
        local_session_id,
        "send_message",
        {"session_id": remote_session_id, "status": "running", "delivery": "reply_started"},
    )


def _record_bash(state_directory: pathlib.Path, local_session_id: str, command: str, *, background: bool = False) -> None:
    payload = {
        "session_id": local_session_id,
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": command, **({"run_in_background": True} if background else {})},
        "tool_response": {"backgroundTaskId": "wait-task"} if background else "",
    }
    result = _fork_runner.run_script(
        _HOOK,
        argv=("posttooluse",),
        input=json.dumps(payload),
        env=_environment(state_directory),
    )
    assert result.returncode == 0


def test_pending_observation_emits_stop_hook_event_and_additional_context(tmp_path: pathlib.Path) -> None:
    local_session_id = "pending-output"
    state_path = session_state.state_path(local_session_id)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "agents_server_sessions": {
                    "session-b": {"pending_observation": True, "owner_agent_id": "main"},
                    "session-a": {"pending_observation": True, "owner_agent_id": "main"},
                }
            }
        ),
        encoding="utf-8",
    )

    output = json.loads(_run_stop(tmp_path, local_session_id))

    assert "decision" not in output
    hook_output = output["hookSpecificOutput"]
    assert hook_output["hookEventName"] == "Stop"
    assert _WARNING_BODY in hook_output["additionalContext"]
    assert "対象session: session-a, session-b" in hook_output["additionalContext"]
    assert _NEXT_ACTION_PATTERN.search(hook_output["additionalContext"]) is not None
    assert "成果を回収する主体が残らない" not in hook_output["additionalContext"]
    assert "`send_message`" not in hook_output["additionalContext"]
    assert "ホストが待機コマンドを停止した場合" not in hook_output["additionalContext"]


def test_start_only_record_emits_warning(tmp_path: pathlib.Path) -> None:
    _record_start(tmp_path, "start-only", "remote-start-only")
    assert _run_stop(tmp_path, "start-only")


def test_main_stop_warns_only_sessions_started_by_main(tmp_path: pathlib.Path) -> None:
    local_session_id = "owner-filter"
    _record_operation(
        tmp_path,
        local_session_id,
        "start",
        {"session_id": "remote-child", "status": "running"},
        agent_id="child-1",
    )
    _record_start(tmp_path, local_session_id, "remote-main")

    main_output = _run_stop(tmp_path, local_session_id)
    assert "remote-main" in main_output
    assert "remote-child" not in main_output

    child_output = _run_stop(tmp_path, local_session_id, agent_id="child-1")
    assert "remote-child" in child_output
    assert "remote-main" not in child_output


def test_subagent_transcript_path_does_not_identify_the_caller(tmp_path: pathlib.Path) -> None:
    """サブエージェント名を含む`transcript_path`だけでは呼出主体を分けない。

    Claude Codeはサブエージェント内で発火したフックでも`transcript_path`へ
    セッション本体の記録を渡すため、判別に使うと全ての記録をメインのものと判定する。
    """
    local_session_id = "transcript-not-owner"
    _record_operation(
        tmp_path,
        local_session_id,
        "start",
        {"session_id": "remote-child", "status": "running"},
        agent_id="child-1",
    )
    payload = {
        "session_id": local_session_id,
        "stop_hook_active": False,
        "transcript_path": str(tmp_path / "agent-child-1.jsonl"),
    }
    result = _fork_runner.run_script(
        _STOP_CHECK_RUNNER,
        argv=("agents_server_session_advisor",),
        input=json.dumps(payload),
        env=_environment(tmp_path),
    )
    assert result.returncode == 0
    assert result.stdout == ""


def test_send_message_after_wait_reopens_observation(tmp_path: pathlib.Path) -> None:
    _record_start(tmp_path, "send-after-wait", "remote-send-after-wait")
    _record_running_wait(tmp_path, "send-after-wait", "remote-send-after-wait")
    _record_send_message(tmp_path, "send-after-wait", "remote-send-after-wait")
    assert _run_stop(tmp_path, "send-after-wait")


@pytest.mark.parametrize("intermediate_stop", [False, True])
@pytest.mark.parametrize("resolution", ["wait", "script-wait", "kill", "background-kill"])
def test_public_stop_renotifies_only_after_actual_observation(tmp_path, monkeypatch, resolution, intermediate_stop):
    monkeypatch.setattr(stop, "CHECK_MODULE_NAMES", ("agents_server_session_advisor",))
    session, remote = "public-reopened", "remote-reopened"

    def check():
        result = _run_hook_in_process("stop", {"session_id": session})
        assert result.returncode == 0 and not result.stderr
        return json.loads(result.stdout).get("hookSpecificOutput", {}).get("additionalContext", "")

    _record_start(tmp_path, session, remote)
    assert _WARNING_BODY in check()
    assert not check()
    if resolution == "wait":
        _record_running_wait(tmp_path, session, remote)
    elif resolution == "script-wait":
        _record_bash(
            tmp_path,
            session,
            "uv run --project /plugin/agent-toolkit --locked --no-default-groups "
            "/plugin/agent-toolkit/agent_toolkit/atk.py agents wait",
        )
    elif resolution == "kill":
        _record_operation(tmp_path, session, "kill", {"session_id": remote, "status": "interrupted", "kill_requested": True})
    else:
        result = _run_hook_in_process(
            "posttooluse",
            {
                "session_id": session,
                "tool_name": "mcp__plugin_agent-toolkit_agents_server__kill",
                "tool_input": {"session_id": remote},
                "tool_response": {
                    "content": [
                        {
                            "type": "text",
                            "text": 'MCP tool "plugin:agent-toolkit:agents_server/kill" is still running after 120s.'
                            " It was moved to the background as task task-bg-1 and keeps running;",
                        }
                    ]
                },
            },
        )
        assert result.returncode == 0 and not result.stderr
    assert session_state.read_state(session)["agents_server_sessions"][remote]["pending_observation"] is False
    if intermediate_stop:
        assert not check()
    _record_send_message(tmp_path, session, remote)
    assert session_state.read_state(session)["agents_server_sessions"][remote]["pending_observation"] is True
    assert _WARNING_BODY in check()
    assert not check()


@pytest.mark.parametrize("delivery", ["reply_started", "reply_ambiguous", "steered"])
def test_public_unresolved_followup_preserves_notice(tmp_path, monkeypatch, delivery):
    monkeypatch.setattr(stop, "CHECK_MODULE_NAMES", ("agents_server_session_advisor",))
    session, remote = "unresolved-followup", "remote-followup"
    _record_start(tmp_path, session, remote)
    first = _run_hook_in_process("stop", {"session_id": session})
    assert first.returncode == 0 and not first.stderr and _WARNING_BODY in first.stdout
    fingerprints = session_state.read_state(session)["notice_fingerprints"]
    _record_operation(tmp_path, session, "send_message", {"session_id": remote, "delivery": delivery})
    assert session_state.read_state(session)["notice_fingerprints"] == fingerprints
    repeated = _run_hook_in_process("stop", {"session_id": session})
    assert repeated.returncode == 0 and not repeated.stderr and _WARNING_BODY not in repeated.stdout


def test_public_reopened_child_preserves_other_owner_and_pending_child(tmp_path, monkeypatch):
    monkeypatch.setattr(stop, "CHECK_MODULE_NAMES", ("agents_server_session_advisor",))
    session = "multiple-children"
    for remote, actor in [("child-a", "main"), ("child-b", "main"), ("child-other", "other")]:
        _record_operation(tmp_path, session, "start", {"session_id": remote, "status": "running"}, agent_id=actor)
    for actor in ("main", "other"):
        result = _run_hook_in_process("stop", {"session_id": session, "agent_id": actor})
        assert result.returncode == 0 and not result.stderr and _WARNING_BODY in result.stdout
    fingerprints = session_state.read_state(session)["notice_fingerprints"]
    _record_operation(tmp_path, session, "kill", {"session_id": "child-a", "status": "interrupted"})
    assert session_state.read_state(session)["notice_fingerprints"] == fingerprints
    _record_send_message(tmp_path, session, "child-a")
    state = session_state.read_state(session)
    assert agents_server_observations.pending_session_ids(state, "main") == ["child-a", "child-b"]
    target = "stop|main|agents_server_session_advisor|evaluate"
    assert state["notice_fingerprints"] == {key: value for key, value in fingerprints.items() if key != target}
    result = _run_hook_in_process("stop", {"session_id": session})
    assert result.returncode == 0 and not result.stderr and _WARNING_BODY in result.stdout
    other = _run_hook_in_process("stop", {"session_id": session, "agent_id": "other"})
    assert other.returncode == 0 and not other.stderr and _WARNING_BODY not in other.stdout


@pytest.mark.parametrize(
    ("event", "operation"),
    [
        ("PostToolUse", "kill"),
        ("PostToolUse", "send_message"),
        ("PostToolUseFailure", "kill"),
        ("PostToolUseFailure", "send_message"),
        ("PostToolUseFailure", "wait"),
    ],
)
def test_public_failed_observation_preserves_notice(tmp_path, monkeypatch, operation, event):
    """失敗した観測・追送は未解消状態と配送記録を変更しない。"""
    monkeypatch.setattr(stop, "CHECK_MODULE_NAMES", ("agents_server_session_advisor",))
    session, remote = "failed-observation", "remote-failed"
    _record_start(tmp_path, session, remote)
    first = _run_hook_in_process("stop", {"session_id": session})
    assert first.returncode == 0 and not first.stderr and _WARNING_BODY in first.stdout
    before = session_state.read_state(session)
    payload = {
        "session_id": session,
        "hook_event_name": event,
        "tool_name": "Bash" if operation == "wait" else f"mcp__plugin_agent-toolkit_agents_server__{operation}",
        "tool_input": {"command": "atk agents wait"} if operation == "wait" else {"session_id": remote},
        "tool_response": {"stdout": "", "stderr": "待機失敗", "exit_code": 1}
        if operation == "wait"
        else {"isError": True, "structuredContent": {"session_id": remote, "status": "error"}},
    }
    failed = _run_hook_in_process("posttooluse", payload)
    assert failed.returncode == 0 and not failed.stderr
    after = session_state.read_state(session)
    assert after["notice_fingerprints"] == before["notice_fingerprints"]
    assert after["agents_server_sessions"] == before["agents_server_sessions"]
    repeated = _run_hook_in_process("stop", {"session_id": session})
    assert repeated.returncode == 0 and not repeated.stderr and _WARNING_BODY not in repeated.stdout


@pytest.mark.parametrize("exemption", ["lock", "declaration", "active-stop"])
def test_temporary_stop_exemption_preserves_delivered_fingerprint(tmp_path, monkeypatch, exemption):
    """観測所有・待機表明・再入による一時免除では実解消済みと扱わない。"""
    monkeypatch.setattr(stop, "CHECK_MODULE_NAMES", ("agents_server_session_advisor",))
    session, remote = "temporary-exemption", "remote-temporary"
    payload: dict[str, object] = {"session_id": session}
    _record_start(tmp_path, session, remote)
    first = _run_hook_in_process("stop", payload)
    assert first.returncode == 0 and not first.stderr and _WARNING_BODY in first.stdout
    fingerprints = dict(session_state.read_state(session)["notice_fingerprints"])
    if exemption == "lock":
        monkeypatch.setattr(agents_server_observations, "actively_waited_session_ids", lambda *_args: {remote})
    elif exemption == "declaration":
        monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
        payload["last_assistant_message"] = f"待機中: {remote}"
    else:
        payload["stop_hook_active"] = True
    exempted = _run_hook_in_process("stop", payload)
    assert exempted.returncode == 0 and not exempted.stderr
    assert _WARNING_BODY not in exempted.stdout
    assert session_state.read_state(session)["notice_fingerprints"] == fingerprints
    assert agents_server_observations.pending_session_ids(session_state.read_state(session), "main") == [remote]
    monkeypatch.setattr(agents_server_observations, "actively_waited_session_ids", lambda *_args: set())
    repeated = _run_hook_in_process("stop", {"session_id": session})
    assert repeated.returncode == 0 and not repeated.stderr
    assert _WARNING_BODY not in repeated.stdout


def test_wait_alone_clears_pending_observation(tmp_path: pathlib.Path) -> None:
    _record_start(tmp_path, "wait-clears", "remote-wait-clears")
    _record_running_wait(tmp_path, "wait-clears", "remote-wait-clears")
    _record_send_message(tmp_path, "wait-clears", "remote-wait-clears")
    _record_running_wait(tmp_path, "wait-clears", "remote-wait-clears")
    assert _run_stop(tmp_path, "wait-clears") == ""


def test_kill_alone_clears_pending_observation(tmp_path: pathlib.Path) -> None:
    local_session_id = "kill-clears"
    remote_session_id = "remote-kill-clears"
    _record_start(tmp_path, local_session_id, remote_session_id)
    _record_running_wait(tmp_path, local_session_id, remote_session_id)
    _record_send_message(tmp_path, local_session_id, remote_session_id)
    _record_operation(
        tmp_path,
        local_session_id,
        "kill",
        {"session_id": remote_session_id, "status": "interrupted", "kill_requested": True},
    )
    assert _run_stop(tmp_path, local_session_id) == ""


@pytest.mark.parametrize(
    ("command", "observed"),
    [
        ("atk agents wait", True),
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
    ],
)
def test_agents_wait_through_assigned_variable(tmp_path: pathlib.Path, command: str, observed: bool) -> None:
    local_session_id = "agents-wait-variable"
    _record_start(tmp_path, local_session_id, "remote-variable")
    _record_bash(tmp_path, local_session_id, command)
    warning = _run_stop(tmp_path, local_session_id)
    assert (warning == "") is observed


def test_background_agents_wait_after_env_prefix_clears_pending_observation(tmp_path: pathlib.Path) -> None:
    """`env -u`を前に付けた`atk agents wait`をバックグラウンドで実行して回収したsessionは警告しない。  pyfltr: allow-comment"""
    local_session_id = "agents-wait-env-background"
    _record_start(tmp_path, local_session_id, "remote-env-background")
    _record_bash(
        tmp_path,
        local_session_id,
        "A=/plugin/agent-toolkit/scripts/atk; env -u PYTHONPATH $A agents wait > /managed-temp/wait.out 2>&1",
        background=True,
    )
    assert _run_stop(tmp_path, local_session_id) == ""


def test_agents_wait_resolves_pending_observation_for_all_owned_sessions(tmp_path: pathlib.Path) -> None:
    """待機は呼出主体が所有する全sessionの未観測状態を解消する。"""
    local_session_id = "agents-wait-owned"
    for remote_session_id in ("remote-first", "remote-second"):
        _record_start(tmp_path, local_session_id, remote_session_id)

    _record_bash(tmp_path, local_session_id, "atk agents wait")

    assert _run_stop(tmp_path, local_session_id) == ""


def _status_directory(state_directory: pathlib.Path, local_session_id: str) -> pathlib.Path:
    del state_directory
    return state_paths.state_dir() / "agents-server" / local_session_id


def _register_wait_target(state_directory: pathlib.Path, local_session_id: str, owner: str, remote_session_id: str) -> None:
    """待機主体の待機対象登録簿へ対象を書く。"""
    directory = _status_directory(state_directory, local_session_id) / "wait-targets" / owner
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{remote_session_id}.json").write_text(
        json.dumps({"version": 1, "session_id": remote_session_id}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _owner_wait_lock_path(state_directory: pathlib.Path, local_session_id: str, owner: str) -> pathlib.Path:
    """待機主体の待機所有権ロックのパスを返す。"""
    lock_directory = _status_directory(state_directory, local_session_id) / "wait-locks"
    lock_directory.mkdir(parents=True, exist_ok=True)
    return lock_directory / f"{owner}.lock"


def test_running_agents_wait_lock_satisfies_observation(tmp_path: pathlib.Path) -> None:
    """待機主体がロックを保持し、対象を登録簿へ残している間は警告しない。"""
    local_session_id = "agents-wait-running"
    remote_session_id = "remote-running"
    owner = "root.json"
    _record_start(tmp_path, local_session_id, remote_session_id)
    _register_wait_target(tmp_path, local_session_id, owner, remote_session_id)
    with _owner_wait_lock_path(tmp_path, local_session_id, owner).open("a+b") as lock_file:
        acquire_lock(lock_file, blocking=False)
        try:
            assert _run_stop(tmp_path, local_session_id) == ""
        finally:
            release_lock(lock_file)


def test_wait_target_without_held_lock_still_warns(tmp_path: pathlib.Path) -> None:
    """登録簿に対象が残っていても、待機主体のロックが解放されていれば警告する。"""
    local_session_id = "agents-wait-released"
    remote_session_id = "remote-released"
    owner = "root.json"
    _record_start(tmp_path, local_session_id, remote_session_id)
    _register_wait_target(tmp_path, local_session_id, owner, remote_session_id)
    _owner_wait_lock_path(tmp_path, local_session_id, owner).touch()

    assert _WARNING_BODY in _run_stop(tmp_path, local_session_id)


def test_held_lock_without_registered_target_still_warns(tmp_path: pathlib.Path) -> None:
    """待機主体がロックを保持していても、対象が登録簿に無ければ警告する。"""
    local_session_id = "agents-wait-unregistered"
    remote_session_id = "remote-unregistered"
    owner = "root.json"
    _record_start(tmp_path, local_session_id, remote_session_id)
    with _owner_wait_lock_path(tmp_path, local_session_id, owner).open("a+b") as lock_file:
        acquire_lock(lock_file, blocking=False)
        try:
            assert _WARNING_BODY in _run_stop(tmp_path, local_session_id)
        finally:
            release_lock(lock_file)


def test_waiting_declaration_without_continuation_owner_still_warns(tmp_path: pathlib.Path) -> None:
    """継続を所有する主体を起動形態から確かめられない場合（run-skillの単一入力起動やメイン）は、待機表明でも警告する。"""
    local_session_id = "waiting-declared"
    remote_session_id = "remote-waiting-declared"
    _record_start(tmp_path, local_session_id, remote_session_id)

    output = _run_stop(tmp_path, local_session_id, last_assistant_message=f"待機中: {remote_session_id}")

    assert _WARNING_BODY in output
    assert f"対象session: {remote_session_id}" in output


@pytest.mark.parametrize("option", ["-h", "--help"])
def test_wait_help_leaves_the_result_unobserved(tmp_path: pathlib.Path, option: str) -> None:
    _record_start(tmp_path, "wait-help", "remote-wait-help")

    _record_bash(tmp_path, "wait-help", f"atk agents wait {option}")
    assert agents_server_observations.has_pending_owned_observation(_read_state(tmp_path, "wait-help"), "main")
    assert _WARNING_BODY in _run_stop(tmp_path, "wait-help")

    _record_bash(tmp_path, "wait-help", "timeout 60 atk agents wait")
    assert not agents_server_observations.has_pending_owned_observation(_read_state(tmp_path, "wait-help"), "main")


def test_delegate_waiting_declaration_is_excluded_only_for_that_stop(tmp_path: pathlib.Path) -> None:
    """委譲先の待機表明はそのStopだけ除外し、未観測を保存したまま次のStopで再び警告する。実受領で解消する。"""
    local_session_id = "waiting-declared-later"
    remote_session_id = "remote-waiting-declared-later"
    _record_start(tmp_path, local_session_id, remote_session_id)

    assert _run_stop(tmp_path, local_session_id, last_assistant_message=f"待機中: {remote_session_id}", delegated=True) == ""
    state = _read_state(tmp_path, local_session_id)

    assert agents_server_observations.has_pending_owned_observation(state, "main")
    assert agents_server_observations.pending_session_ids(state, "main") == [remote_session_id]
    assert _WARNING_BODY in _run_stop(
        tmp_path, local_session_id, last_assistant_message="実装完了\n検証結果: 終了コード0", delegated=True
    )

    _record_running_wait(tmp_path, local_session_id, remote_session_id)

    assert _run_stop(tmp_path, local_session_id, last_assistant_message="実装完了", delegated=True) == ""


def test_send_message_acceptance_and_declaration_do_not_resolve(tmp_path: pathlib.Path) -> None:
    """追送の受理と待機表明は観測ではないため、未観測を解消しない。"""
    local_session_id = "waiting-send"
    remote_session_id = "remote-waiting-send"
    _record_start(tmp_path, local_session_id, remote_session_id)
    _record_send_message(tmp_path, local_session_id, remote_session_id)
    assert _run_stop(tmp_path, local_session_id, last_assistant_message=f"待機中: {remote_session_id}", delegated=True) == ""

    output = _run_stop(tmp_path, local_session_id, last_assistant_message="続行する", delegated=True)

    assert _WARNING_BODY in output
    assert f"対象session: {remote_session_id}" in output


def test_waiting_declaration_for_another_session_still_warns(tmp_path: pathlib.Path) -> None:
    """待機表明が別のsessionを指す場合は未観測のsessionを警告する。"""
    local_session_id = "waiting-other"
    remote_session_id = "remote-waiting-other"
    _record_start(tmp_path, local_session_id, remote_session_id)

    output = _run_stop(tmp_path, local_session_id, last_assistant_message="待機中: remote-waiting-other-2")

    assert _WARNING_BODY in output
    assert f"対象session: {remote_session_id}" in output


def test_response_without_waiting_declaration_still_warns(tmp_path: pathlib.Path) -> None:
    """待機表明を持たない応答では未観測のsessionを警告する。"""
    local_session_id = "waiting-absent"
    remote_session_id = "remote-waiting-absent"
    _record_start(tmp_path, local_session_id, remote_session_id)

    output = _run_stop(
        tmp_path,
        local_session_id,
        last_assistant_message="実装完了\n検証結果: 終了コード0、警告なし",
    )

    assert _WARNING_BODY in output
    assert f"対象session: {remote_session_id}" in output


def test_wait_response_resolves_pending_observation_for_unselected_sessions(tmp_path: pathlib.Path) -> None:
    """終了1件を返した待機でも、同じ呼出主体の残るsessionの未観測状態を解消する。"""
    local_session_id = "wait-unselected"
    for remote_session_id in ("remote-selected", "remote-unselected"):
        _record_start(tmp_path, local_session_id, remote_session_id)

    _record_bash(tmp_path, local_session_id, "atk agents wait")

    assert _run_stop(tmp_path, local_session_id) == ""


def test_agents_wait_bash_clears_expired_session_without_result(tmp_path: pathlib.Path) -> None:
    """保持期限切れで結果のないsessionもagents waitの実行後は警告しない。"""
    local_session_id = "agents-wait-expired"
    remote_session_id = "remote-expired"
    state_path = session_state.state_path(local_session_id)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "agents_server_sessions": {
                    remote_session_id: {
                        "status": "expired",
                        "result_available": False,
                        "pending_observation": True,
                        "owner_agent_id": "main",
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    _record_bash(tmp_path, local_session_id, "atk agents wait")

    assert _run_stop(tmp_path, local_session_id) == ""


def test_agents_wait_text_as_argument_does_not_clear_pending_observation(tmp_path: pathlib.Path) -> None:
    local_session_id = "agents-wait-argument"
    remote_session_id = "remote-argument"
    _record_start(tmp_path, local_session_id, remote_session_id)

    _record_bash(tmp_path, local_session_id, "printf '%s' 'atk agents-wait --timeout=1'")

    assert _run_stop(tmp_path, local_session_id)


def test_no_pending_observation_emits_nothing(tmp_path: pathlib.Path) -> None:
    assert _run_stop(tmp_path, "no-state") == ""
    local_session_id = "all-observed"
    state_path = session_state.state_path(local_session_id)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "agents_server_sessions": {
                    "observed": {"pending_observation": False, "owner_agent_id": "main"},
                    "legacy": {"pending_observation": True},
                }
            }
        ),
        encoding="utf-8",
    )
    assert _run_stop(tmp_path, local_session_id) == ""


def test_stop_hook_active_emits_nothing(tmp_path: pathlib.Path) -> None:
    _record_start(tmp_path, "active-stop", "remote-active-stop")
    assert _run_stop(tmp_path, "active-stop", stop_hook_active=True) == ""


def test_malformed_payload_allows_stop(tmp_path: pathlib.Path) -> None:
    result = _fork_runner.run_script(
        _STOP_CHECK_RUNNER,
        argv=("agents_server_session_advisor",),
        input="not-json",
        env=_environment(tmp_path),
    )
    assert result.returncode == 0
    assert result.stdout == ""


def test_recovered_results_only_warn_for_child_still_awaiting_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    path = task_documents.require_role_document(pathlib.Path(__file__).resolve().parents[2], "exec")

    def resolve(identifier, **_kwargs):
        seq = 2 if identifier == "answered" else 1
        head = "統合完了" if identifier == "finished" else "続行できない区分: owner_input\n続行できない理由: 統合先の選択が要る"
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
        advisor,
        "read_state",
        lambda _: {
            "agents_server_sessions": {
                identifier: {"owner_agent_id": "main", "pending_observation": False}
                for identifier in ("answered", "awaiting", "finished")
            }
        },
    )
    monkeypatch.setattr(agents_server_observations, "retained_running_session_ids", lambda *_, **_kwargs: [])
    monkeypatch.setattr(advisor, "_notice", lambda item, **_kwargs: item.body)

    assert continuation_wait.continuation_wait_seconds("answered") is None
    assert continuation_wait.continuation_wait_seconds("awaiting") == 42
    assert continuation_wait.continuation_wait_seconds("finished") is None
    decision, body = advisor.evaluate(json.dumps({"session_id": "owner"}))
    assert decision == "notify"
    assert body == "応答待ち: awaiting（返却から 42 秒）"


def test_stop_delivers_reply_notice_once_per_return(tmp_path, monkeypatch):
    monkeypatch.setattr(agents_server_observations, "retained_running_session_ids", lambda *_, **_kwargs: [])
    turn_seq = 1
    monkeypatch.setattr(advisor, "continuation_wait_snapshot", lambda _: (turn_seq, 42))
    session_state.update_state(
        "owner",
        lambda state: {
            **state,
            "agents_server_sessions": {
                "awaiting": {"owner_agent_id": "main", "pending_observation": False},
                "discarded": {"owner_agent_id": "main", "pending_observation": False, "kill_requested": True},
            },
        },
    )
    payload = json.dumps({"session_id": "owner"})

    first = advisor.evaluate(payload)
    assert first[0] == "notify" and "応答待ち: awaiting（返却から 42 秒）" in first[1]
    assert "discarded" not in first[1]
    assert advisor.evaluate(payload) == first
    notice.record_delivery(first[1])
    assert advisor.evaluate(payload) == ("approve", "")
    assert "awaiting" in advisor.compact_wait_notice("owner", "main")
    turn_seq = 2
    assert advisor.evaluate(payload) == first


def test_runner_agent_is_pending_until_the_wait_hands_over_its_result(monkeypatch: pytest.MonkeyPatch) -> None:
    """待機の実行の有無によらず、担当のDBに受け取るものが残る間だけ警告する。  pyfltr: allow-comment"""
    monkeypatch.setattr(advisor, "_notice", lambda item, **_kwargs: item.body)
    attempted = False

    def warned() -> bool:
        session_state.update_state(
            "owner",
            lambda state: {
                **state,
                "agents_server_sessions": {
                    "a2-child": {"owner_agent_id": "main", "pending_observation": not attempted},
                    "a2-other": {"owner_agent_id": "subagent", "pending_observation": True},
                },
            },
        )
        decision, body = advisor.evaluate(json.dumps({"session_id": "owner"}))
        assert "a2-other" not in body
        return decision == "notify" and "a2-child" in body

    with agents_db.connect() as connection:
        for agent_id in ("a2-child", "a2-other"):
            agents_db.create(
                connection,
                agent_id=agent_id,
                owner_root="owner",
                owner_writer="root.json",
                launcher="owner",
                parent_id=None,
                cwd="/work",
                caller={"environment": {}},
                plugin_root="/plugin",
                launch={"mode": "explore"},
                row={"turn_seq": 1},
            )
        assert warned()
        attempted = True
        assert warned()
        opening = agents_db.opening_request(connection, "a2-child")
        assert opening is not None
        agents_db.finish_turn(
            connection, "a2-child", turn_seq=1, row={"turn_seq": 1}, result={"status": "completed"}, answers={opening: {}}
        )
        assert warned()
        agents_db.consume(connection, [row["id"] for row in agents_db.pending_reports(connection, ["a2-child"])])
        assert not warned()
        attempted = False
        assert not warned()


@pytest.mark.parametrize("by_replacement", [True, False])
@pytest.mark.parametrize("left", ["running", "result", "reply"])
def test_runner_agent_received_by_another_conversation_is_not_pending(
    monkeypatch: pytest.MonkeyPatch, by_replacement: bool, left: str
) -> None:
    """別の会話が交代か引き取りで受け取る担当は、起動した会話へ案内せず、待機の対象とそろえる。  pyfltr: allow-comment"""
    monkeypatch.setattr(advisor, "_notice", lambda item, **_kwargs: item.body)
    record = {"agents_server_sessions": {"a2-child": {"owner_agent_id": "main", "pending_observation": False}}}
    monkeypatch.setattr(advisor, "read_state", lambda _: record)
    monkeypatch.setattr(agents_server_observations, "_registered_wait_targets", lambda *_: {"a2-child"})
    if left == "reply":
        monkeypatch.setattr(advisor, "continuation_wait_snapshot", lambda _: (1, 42))

    active = session_registry.ACTIVE_PHASES

    def receivers() -> list[str]:
        found = []
        for conversation in ("before", "after"):
            identity = shared_roots.StatusFileIdentity(conversation, "root.json", None)
            monkeypatch.setattr(shared_roots, "resolve_wait_identity", lambda *_, identity=identity: identity)
            decision, _ = advisor.evaluate(json.dumps({"session_id": conversation}))
            waits = runner_wait.targets(conversation, "root.json", conversation) != []
            pending = agents_server_observations.has_pending_owned_observation(record, "main", conversation_id=conversation)
            assert pending is waits
            retained = agents_server_observations.retained_running_session_ids(record, "main", conversation_id=conversation)
            assert retained == (["a2-child"] if waits and session_registry.resolve("a2-child").phase in active else [])
            if decision == "notify":
                found.append(conversation)
        return found

    with agents_db.connect() as connection:
        opening = agents_db.create(
            connection,
            agent_id="a2-child",
            owner_root="before",
            owner_writer="root.json",
            launcher="before",
            parent_id=None,
            cwd="/work",
            caller={"environment": {}},
            plugin_root="/plugin",
            launch={"mode": "explore"},
            row={"turn_seq": 1},
        )
        assert receivers() == ["before"]
        result = {"status": "completed"} if left == "result" else None
        agents_db.update(connection, "a2-child", resume={})
        agents_db.finish_turn(connection, "a2-child", turn_seq=1, row={"turn_seq": 1}, result=result, answers={opening: {}})
        assert receivers() == ([] if left == "running" else ["before"])
        if by_replacement:
            replacement = agents_db.request_replacement(
                connection,
                "a2-child",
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
            agents_db.update(connection, "a2-child", state="active")
        assert receivers() == ["after"]
