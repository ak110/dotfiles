"""`implement`の保留解除の後に届く完了報告の案内を、hookの入出力で確かめる。 pyfltr: allow-comment"""

import json
import os
import pathlib

import pytest

from agent_toolkit._hooks import posttooluse, termination_evidence, user_prompt_submit

_SESSION = "implement-completion"
_NAME = "20261201-010203-001.md"
_ATK = "/plugin/scripts/atk"


def _save_awi(source: str, *, state: str = "inbox", name: str = _NAME, merge_branch: bool = True) -> None:
    root = pathlib.Path(os.environ["AGENT_TOOLKIT_PRIVATE_NOTES"]) / name[:4] / name[4:6]
    root.mkdir(parents=True, exist_ok=True)
    branch = "merge_branch: fix/example\n" if merge_branch else ""
    (root / name).write_text(
        f"---\ntarget_repo: github.com/example/repo\ntype: awi\nstate: {state}\nsource: {source}\n{branch}---\n\n# 件名\n",
        encoding="utf-8",
    )


def _prompt(text: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert user_prompt_submit.main(json.dumps({"session_id": _SESSION, "cwd": "/", "prompt": text})) == 0
    capsys.readouterr()


def _post(
    command: str, capsys: pytest.CaptureFixture[str], *, event: str = "PostToolUse", tool_use_id: str = "unhold", **extra
) -> str:
    payload = {
        "session_id": _SESSION,
        "cwd": "/",
        "hook_event_name": event,
        "tool_name": "Bash",
        "tool_use_id": tool_use_id,
        "tool_input": {"command": command},
        "tool_response": {"stdout": "", "stderr": "", "interrupted": False},
        **extra,
    }
    assert posttooluse.main(json.dumps(payload)) == 0
    output = capsys.readouterr().out
    return json.loads(output).get("hookSpecificOutput", {}).get("additionalContext", "") if output else ""


@pytest.mark.parametrize(
    ("launch", "source"),
    [
        ("/atk-mode implement 直して", "implement"),
        ("/agent-toolkit:atk-mode implement 直して", "implement"),
        ("/implement 直して", "implement"),
        # implementが既存の詳細化済みAWIをマージ用へ更新した場合も、sourceによらず案内する。 pyfltr: allow-comment
        ("/atk-mode implement 直して", "process-wi"),
    ],
)
def test_notice_after_unholding_merge_awi(capsys, launch, source):
    _prompt(launch, capsys)
    _prompt("方針はそれで合っている", capsys)
    # implementの手順が使う起草のスキルを起動しても、ユーザーが名指しした作業は替わらない。 pyfltr: allow-comment
    termination_evidence.observe_tool(
        json.dumps(
            {
                "session_id": _SESSION,
                "cwd": "/",
                "tool_name": "Skill",
                "tool_use_id": "skill",
                "tool_input": {"skill": "agent-toolkit:add-awi-by-user"},
            }
        ),
        after=True,
    )
    _save_awi(source)
    context = _post(f"{_ATK} wi unhold {_NAME}", capsys)
    assert 'kind="notice"' in context
    assert "完了で終える場合は" in context
    for point in ("工程3", "工程5", 'kind: "completion"', "atk agents-exit-session --after-completion", _NAME):
        assert point in context
    assert "完了で終える場合は" not in _post(f"{_ATK} wi unhold {_NAME}", capsys, tool_use_id="again")


@pytest.mark.parametrize(
    ("prompts", "source", "command", "extra"),
    [
        pytest.param(["/atk-mode implement 直して"], "implement", f"{_ATK} wi hold {_NAME}", {}, id="other-subcommand"),
        pytest.param(["/atk-mode implement 直して"], "implement", f"{_ATK} wi unhold --help", {}, id="help"),
        pytest.param(
            ["/atk-mode implement 直して"],
            "implement",
            f"{_ATK} wi unhold {_NAME}",
            {"event": "PostToolUseFailure"},
            id="failed",
        ),
        pytest.param(
            ["/atk-mode implement 直して"], "implement", f"{_ATK} wi unhold {_NAME}", {"agent_id": "child"}, id="subagent"
        ),
        pytest.param(["/atk-mode implement 直して"], "implement", f"{_ATK} wi unhold {_NAME}", {"turn_id": "turn"}, id="codex"),
        pytest.param(["/atk-mode process-wi"], "implement", f"{_ATK} wi unhold {_NAME}", {}, id="process-wi"),
        pytest.param(["/atk-mode process-loop"], "implement", f"{_ATK} wi unhold {_NAME}", {}, id="process-loop"),
        pytest.param(
            ["/atk-mode implement 直して", "/atk-mode process-user-comments"],
            "implement",
            f"{_ATK} wi unhold {_NAME}",
            {},
            id="replaced-by-later-launch",
        ),
        pytest.param(
            ["/implement 直して", "/process-user-comments"],
            "implement",
            f"{_ATK} wi unhold {_NAME}",
            {},
            id="replaced-by-later-direct-launch",
        ),
        pytest.param(["保留を解いて"], "implement", f"{_ATK} wi unhold {_NAME}", {}, id="unknown-work"),
    ],
)
def test_no_notice_outside_implement_completion(capsys, prompts, source, command, extra):
    for text in prompts:
        _prompt(text, capsys)
    _save_awi(source)
    assert "完了で終える場合は" not in _post(command, capsys, **extra)


def test_no_notice_when_awi_remains_on_hold(capsys):
    _prompt("/atk-mode implement 直して", capsys)
    _save_awi("implement", state="hold")
    assert "完了で終える場合は" not in _post(f"{_ATK} wi unhold {_NAME}", capsys)


@pytest.mark.parametrize("source", ["implement", "process-wi"])
def test_no_notice_for_awi_without_merge_branch(capsys, source):
    _prompt("/atk-mode implement 直して", capsys)
    _save_awi(source, merge_branch=False)
    assert "完了で終える場合は" not in _post(f"{_ATK} wi unhold {_NAME}", capsys)
