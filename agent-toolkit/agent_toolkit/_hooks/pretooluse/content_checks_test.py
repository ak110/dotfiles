# pylint: disable=protected-access
"""agent-toolkit/agent_toolkit/_hooks/pretooluse/content_checks.py のテスト。

subprocessで起動しexit code・stderr・stdoutを検証する。
"""

import json
import pathlib

import pytest

from agent_toolkit._testing.pretooluse_support import (
    _additional_context,
    _plan_file_state_env,
    _read_session_state,
    _run,
    _write_session_state,
)


def _writing_ready_env(tmp_path: pathlib.Path, session_id: str) -> dict[str, str]:
    _write_session_state(tmp_path, session_id, {})
    return _plan_file_state_env(tmp_path)


@pytest.mark.parametrize("suffix", [".py", ".md"])
def test_trailing_tool_boundary_tags_warn(
    suffix: str,
    tmp_path: pathlib.Path,
) -> None:
    if suffix == ".md":
        target = tmp_path / ".claude/plans/example.md"
        target.parent.mkdir(parents=True)
    else:
        target = tmp_path / "example.py"
    result = _run(
        {
            "tool_name": "Write",
            "tool_input": {"file_path": str(target), "content": "本文\n</content>\n</invoke>\n"},
            "session_id": f"boundary-{suffix}",
        },
        env_overrides={**_writing_ready_env(tmp_path, f"boundary-{suffix}"), "HOME": str(tmp_path)},
    )
    assert result.returncode == 0
    assert "ツール境界タグ" in result.stdout


def test_trailing_tool_boundary_tags_in_regular_markdown_are_allowed(tmp_path: pathlib.Path) -> None:
    result = _run(
        {
            "tool_name": "Write",
            "tool_input": {"file_path": str(tmp_path / "note.md"), "content": "本文\n</content>\n</invoke>\n"},
            "session_id": "boundary-regular-markdown",
        },
        env_overrides=_writing_ready_env(tmp_path, "boundary-regular-markdown"),
    )
    assert result.returncode == 0


class TestLanguageRewrite:
    @pytest.mark.parametrize("text,expected", [("Read the evidence.", 2), ("根拠を確認します。", 0), ("了解した。", 0)])
    def test_current_text_controls_decision_with_legacy_state(self, tmp_path: pathlib.Path, text: str, expected: int) -> None:
        sid = "language-current-text"
        legacy = {"english_warning_count": 2, "english_warning_msg_id": "same", "unrelated": True}
        _write_session_state(tmp_path, sid, legacy)
        payload = {
            "tool_name": "AskUserQuestion",
            "tool_input": {"questions": [{"question": f"確認区分: 選好: 対象範囲\n{text}", "header": "確認", "options": []}]},
            "session_id": sid,
        }
        for attempt in range(2):
            result = _run(payload, env_overrides=_plan_file_state_env(tmp_path))
            assert result.returncode == 0
            assert not result.stderr
            saved = _read_session_state(tmp_path, sid)
            assert all(saved[key] == value for key, value in legacy.items())
            if expected == 2 and attempt == 0:
                specific = json.loads(result.stdout)["hookSpecificOutput"]
                assert specific.get("permissionDecision") != "deny"
                reason = specific["additionalContext"]
                assert "日本語で書き直" in reason
                assert "識別子・コマンド・正式名" in reason
                assert reason.rstrip().endswith("</atk-auto>")
            else:
                specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
                assert specific.get("permissionDecision") != "deny"

    def test_control_characters_in_input_do_not_leak_into_notice(self, tmp_path: pathlib.Path) -> None:
        result = _run(
            {
                "tool_name": "AskUserQuestion",
                "tool_input": {
                    "questions": [
                        {
                            "question": "確認区分: 選好: 対象範囲\nThe process \x1b[2J \x00 finished.",
                            "header": "確認",
                            "options": [],
                        }
                    ]
                },
            },
            env_overrides=_plan_file_state_env(tmp_path),
        )
        assert result.returncode == 0
        assert not result.stderr
        specific = json.loads(result.stdout)["hookSpecificOutput"]
        assert specific.get("permissionDecision") != "deny"
        assert specific["additionalContext"]
        assert "\x1b" not in specific["additionalContext"]
        assert "\x00" not in specific["additionalContext"]


class TestGeneralBehavior:
    @pytest.mark.parametrize(
        "payload",
        [
            {"tool_name": "Bash", "tool_input": {"command": "echo \ufffd"}},
            {"tool_name": "Write"},
            {"tool_name": "Write", "tool_input": {"file_path": "a.txt", "content": "こんにちは世界"}},
        ],
    )
    def test_allowed(self, payload: dict):
        result = _run(payload)
        assert result.returncode == 0

    def test_invalid_json(self):
        """不正JSONはフックを無効化（安全側）。"""
        result = _run("this is not json")
        assert result.returncode == 0


@pytest.mark.parametrize(
    ("name", "body", "required"),
    [
        ("new.ps1", "本文\n", "CRLF"),
        ("uv.lock", "version = 1\n", "uv add"),
        ("pyproject.toml", "dependencies = []\n", "uv add"),
    ],
)
def test_edit_warning_keeps_specific_recovery(tmp_path, name, body, required):
    target = tmp_path / name
    result = _run(
        {"tool_name": "Write", "tool_input": {"file_path": str(target), "content": body}, "session_id": "restricted-" + name},
        env_overrides={**_writing_ready_env(tmp_path, "restricted-" + name), "HOME": str(tmp_path)},
    )
    assert result.returncode == 0
    notice = _additional_context(result)
    assert required in notice
    assert "委譲元へ返す" not in notice
    assert "許可される担当" not in notice
