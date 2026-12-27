import json
import pathlib

import pytest

from agent_toolkit._common import session_state
from agent_toolkit._testing.dispatch_support import _existing_work_contract as _existing_work_contract
from agent_toolkit._testing.pretooluse_support import (
    _make_plan_file,
    _plan_file_state_env,
    _run,
    _user_facing_payload,
    _write_session_state,
)


class TestAtkContractBeforeQuestion:
    _SUBCOMMAND = "atk wi process-loop stop"

    def _payload(self, field: str, session_id: str) -> dict:
        payload = _user_facing_payload(field, f"`{self._SUBCOMMAND}`の扱いを選んでください。")
        payload["session_id"] = session_id
        return payload

    @pytest.mark.parametrize("field", ["question", "header", "label", "description"])
    def test_unobserved_subcommand_is_not_blocked(self, tmp_path: pathlib.Path, field: str) -> None:
        session_id = f"contract-{field}"
        session_state.update_state(
            session_id,
            lambda state: {**state, "ask_user_review_unavailable_reason": "テストのため送信前レビューを省略"},
        )
        result = _run(self._payload(field, session_id), env_overrides=_plan_file_state_env(tmp_path))

        assert result.returncode == 0
        specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
        assert specific.get("permissionDecision") != "deny"
        assert result.stderr == ""

    def test_question_without_subcommand_is_not_blocked(self, tmp_path: pathlib.Path) -> None:
        session_state.update_state(
            "contract-absent",
            lambda state: {**state, "ask_user_review_unavailable_reason": "テストのため送信前レビューを省略"},
        )
        payload = _user_facing_payload("question", "process-loopの扱いを選んでください。")
        payload["session_id"] = "contract-absent"

        result = _run(payload, env_overrides=_plan_file_state_env(tmp_path))

        assert result.returncode == 0
        specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
        assert specific.get("permissionDecision") != "deny"
        assert result.stderr == ""

    def test_exit_plan_mode_is_not_blocked(self, tmp_path: pathlib.Path) -> None:
        payload = {
            "tool_name": "ExitPlanMode",
            "tool_input": {"plan": f"`{self._SUBCOMMAND}`でprocess-loopを止める。"},
            "session_id": "contract-plan",
        }

        result = _run(payload, env_overrides=_plan_file_state_env(tmp_path))

        assert result.returncode == 0
        specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
        assert specific.get("permissionDecision") != "deny"
        assert result.stderr == ""


class TestPlanModeSkillCallSites:
    _state_env = staticmethod(_plan_file_state_env)

    @pytest.mark.parametrize("skill_name", ["agent-toolkit:atk-mode", "atk-mode"])
    def test_allowed_outside_plan_mode(self, tmp_path: pathlib.Path, skill_name: str):
        env = self._state_env(tmp_path)
        result = _run(
            {
                "tool_name": "Skill",
                "tool_input": {"skill": skill_name},
                "session_id": "outside-plan",
                "permission_mode": "default",
            },
            env_overrides=env,
        )
        assert result.returncode == 0
        assert result.stdout == ""

    def test_allowed_in_plan_mode(self, tmp_path: pathlib.Path):
        env = self._state_env(tmp_path)
        result = _run(
            {
                "tool_name": "Skill",
                "tool_input": {"skill": "agent-toolkit:atk-mode", "args": "write-plan"},
                "session_id": "inside-plan",
                "permission_mode": "plan",
            },
            env_overrides=env,
        )
        assert result.returncode == 0
        assert result.stdout == ""

    def test_other_skills_unaffected_outside_plan_mode(self, tmp_path: pathlib.Path):
        env = self._state_env(tmp_path)
        result = _run(
            {
                "tool_name": "Skill",
                "tool_input": {"skill": "agent-basics:writing-standards"},
                "session_id": "other-skill",
                "permission_mode": "default",
            },
            env_overrides=env,
        )
        assert result.returncode == 0
        assert result.stdout == ""


def test_plan_file_write_is_not_denied(tmp_path: pathlib.Path):
    home = tmp_path / "home"
    plan = _make_plan_file(home)
    env = _plan_file_state_env(tmp_path, home)
    _write_session_state(tmp_path, "plan-write", {"plan_mode_skill_invoked": True})
    result = _run(
        {
            "tool_name": "Write",
            "tool_input": {"file_path": str(plan), "content": "# t\n"},
            "session_id": "plan-write",
            "permission_mode": "default",
        },
        env_overrides=env,
    )
    assert result.returncode == 0
    specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
    assert specific.get("permissionDecision") != "deny"
