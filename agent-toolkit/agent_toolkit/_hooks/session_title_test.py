import json
import pathlib

import pytest

from agent_toolkit._common import session_state, skill_modes, wi_origin
from agent_toolkit._hooks import posttooluse, rules_context, user_prompt_submit


@pytest.mark.parametrize("codex", [False, True])
def test_consultation_history_survives_other_skill(codex, capsys):
    session = "consultation-history"
    payload = {"session_id": session, "prompt": "/agent-toolkit:atk-mode add-awi-by-user"}
    if codex:
        payload["turn_id"] = "turn"
        payload["prompt"] = "$agent-toolkit:atk-mode add-awi-by-user"
    user_prompt_submit.main(json.dumps(payload))
    capsys.readouterr()
    assert session_state.read_state(session)["add_awi_skill_invoked"] is True
    posttooluse.main(
        json.dumps(
            {
                "hook_event_name": "PostToolUse",
                "session_id": session,
                "tool_name": "Skill",
                "tool_input": {"skill": skill_modes.PROCESS_WI},
            }
        )
    )
    capsys.readouterr()
    assert session_state.read_state(session)["session_title_kind"] == "process-wi"
    assert session_state.read_state(session)["add_awi_skill_invoked"] is True


@pytest.mark.parametrize(
    "skill,arguments,kind",
    [
        ("process-wi", "", "process-wi"),
        ("process-wi", "single-lane 追記", "single-lane"),
        ("process-wi", "all-repos", "all-repos"),
        ("process-wi", "single-lanex", "process-wi"),
    ],
)
@pytest.mark.parametrize("manual", [False, True])
def test_command_hooks_name_session(
    skill: str,
    arguments: str,
    kind: str,
    manual: bool,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = "title-test"
    session_state.update_state(session, lambda state: {**state, "current_plan_file_path": "C:\\plans\\18-1921_画像整理.md"})
    if not manual:
        launch = {"source": "run-skill", "skill": f"agent-toolkit:{skill}", "arguments": arguments}
        monkeypatch.setenv("AGENT_TOOLKIT_SESSION_START_INPUT", json.dumps(launch, ensure_ascii=False))
        payload = {"hook_event_name": "SessionStart", "source": "startup", "session_id": session}
        assert rules_context.main(json.dumps(payload), host="claude") == 0
        capsys.readouterr()
        monkeypatch.delenv("AGENT_TOOLKIT_SESSION_START_INPUT")

    (tmp_path / "after-restart").mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "after-restart"))
    payload = {"session_id": session, "prompt": f"/atk-mode {skill} {arguments}" if manual else "続ける"}
    user_prompt_submit.main(json.dumps(payload))
    title = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["sessionTitle"]

    assert title == ("process-wi all-repos" if kind == "all-repos" else kind)
    user_prompt_submit.main(json.dumps({**payload, "session_title": "手動の名前"}))
    output = capsys.readouterr().out
    assert not output or "sessionTitle" not in json.loads(output)["hookSpecificOutput"]
    user_prompt_submit.main(json.dumps({**payload, "session_title": title}))
    output = capsys.readouterr().out
    assert not output or "sessionTitle" not in json.loads(output)["hookSpecificOutput"]


@pytest.mark.parametrize(
    "prompt,codex",
    [
        ("/atk-mode add-awi-by-user https://example.com/a", False),
        ("/agent-toolkit:atk-mode add-awi-by-user", False),
        ("$atk-mode add-awi-by-user 入力", True),
    ],
)
def test_user_typed_entry_starts_submission(prompt, codex, capsys):
    session = f"entry-submission-{codex}-{len(prompt)}"
    payload = {"session_id": session, "prompt": prompt}
    if codex:
        payload["turn_id"] = "turn"
    user_prompt_submit.main(json.dumps(payload))
    output = capsys.readouterr().out
    state = session_state.read_state(session)
    assert state["wi_source"] == "add-awi-by-user"
    assert state["add_awi_skill_invoked"] is True
    assert "session_title_kind" not in state
    assert not output or "sessionTitle" not in json.loads(output).get("hookSpecificOutput", {})


def test_first_work_of_a_new_request_replaces_the_wi_source() -> None:
    session = "switch-work"
    environment = {"CLAUDE_CODE_SESSION_ID": session}

    def prompt(text: str) -> None:
        user_prompt_submit.main(json.dumps({"session_id": session, "prompt": text}))

    def skill(name: str) -> None:
        posttooluse.main(
            json.dumps(
                {
                    "hook_event_name": "PostToolUse",
                    "session_id": session,
                    "tool_name": "Skill",
                    "tool_input": {"skill": f"agent-toolkit:{name}"},
                }
            )
        )

    prompt("/atk-mode add-awi-by-user")
    skill("process-wi")
    assert wi_origin.current(environment) == "add-awi-by-user"
    prompt("続けて")
    skill("draft-wi")
    assert wi_origin.current(environment) == "add-awi-by-user"
    prompt("次は実装を頼む")
    skill("implement")
    assert wi_origin.current(environment) == "implement"
    prompt("<task-notification>完了</task-notification>")
    skill("review-session")
    assert wi_origin.current(environment) == "implement"
    prompt("/atk-mode process-wi")
    assert wi_origin.current(environment) == "process-wi"


def test_user_typed_entry_starts_autonomous_work(capsys):
    session = "entry-process-wi"
    user_prompt_submit.main(json.dumps({"session_id": session, "prompt": "/atk-mode process-wi single-lane 追記"}))
    capsys.readouterr()
    state = session_state.read_state(session)
    assert state["wi_source"] == "process-wi"
    assert state["process_wi_skill_invoked"] is True
    assert state["session_title_kind"] == "single-lane"
    assert "add_awi_skill_invoked" not in state


@pytest.mark.parametrize("arguments", ["add-awi-by-user https://example.com/a", "process-wi all-repos", "process-loop"])
@pytest.mark.parametrize("skill", ["agent-toolkit:atk-mode", "atk-mode"])
def test_agent_invoked_entry_grants_no_state(skill, arguments, capsys):
    session = f"entry-agent-{skill}-{arguments.split()[0]}"
    posttooluse.main(
        json.dumps(
            {
                "hook_event_name": "PostToolUse",
                "session_id": session,
                "tool_name": "Skill",
                "tool_input": {"skill": skill, "args": arguments},
            }
        )
    )
    capsys.readouterr()
    state = session_state.read_state(session)
    assert not state.get("add_awi_skill_invoked")
    assert not state.get("process_wi_skill_invoked")
    assert "session_title_kind" not in state


def test_delegated_first_input_grants_no_state(monkeypatch, capsys):
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    session = "entry-delegated"
    user_prompt_submit.main(json.dumps({"session_id": session, "prompt": "/atk-mode add-awi-by-user"}))
    capsys.readouterr()
    state = session_state.read_state(session)
    assert not state.get("add_awi_skill_invoked")
    assert not state.get("process_wi_skill_invoked")


def test_entry_without_named_work_starts_nothing(capsys):
    session = "entry-general"
    user_prompt_submit.main(json.dumps({"session_id": session, "prompt": "/atk-mode この不具合を直して"}))
    capsys.readouterr()
    state = session_state.read_state(session)
    assert not state.get("add_awi_skill_invoked")
    assert not state.get("process_wi_skill_invoked")
