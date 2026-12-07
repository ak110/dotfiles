import json
import pathlib

import pytest

from agent_toolkit._hooks import user_prompt_submit
from agent_toolkit._testing.posttooluse_support import _ask_user_question_payload, _run

_FIRST = "20261206-194633-001.md"
_SECOND = "20261207-085729-001.md"
_MARKER = "発話にWIのファイル名がある"
_CLAUDE: dict[str, str] = {}
_CODEX = {"model": "gpt-test", "turn_id": "turn-test"}


def _prompt_notices(capsys: pytest.CaptureFixture[str], session_id: str, prompt: str, **fields: object) -> list[str]:
    assert user_prompt_submit.main(json.dumps({"session_id": session_id, "prompt": prompt, **fields})) == 0
    out = capsys.readouterr().out
    context = json.loads(out)["hookSpecificOutput"].get("additionalContext", "") if out else ""
    return [line for line in context.splitlines() if _MARKER in line]


@pytest.mark.parametrize("host_fields", [_CLAUDE, _CODEX], ids=["claude", "codex"])
def test_prompt_with_one_name_receives_lookup_command(capsys: pytest.CaptureFixture[str], host_fields: dict) -> None:
    notices = _prompt_notices(capsys, f"wi-name-one-{len(host_fields)}", f"{_FIRST} これの動作確認がしたい。", **host_fields)
    assert len(notices) == 1
    assert f"`atk wi show {_FIRST}`" in notices[0]
    assert "`--target-repo`を省くと全リポジトリから探す" in notices[0]


@pytest.mark.parametrize("host_fields", [_CLAUDE, _CODEX], ids=["claude", "codex"])
def test_prompt_with_two_names_lists_both_in_one_notice(capsys: pytest.CaptureFixture[str], host_fields: dict) -> None:
    prompt = f"{_FIRST}と{_SECOND}を見て。{_FIRST}を先に。"
    notices = _prompt_notices(capsys, f"wi-name-two-{len(host_fields)}", prompt, **host_fields)
    assert len(notices) == 1
    assert f"`atk wi show {_FIRST} {_SECOND}`" in notices[0]


@pytest.mark.parametrize("host_fields", [_CLAUDE, _CODEX], ids=["claude", "codex"])
@pytest.mark.parametrize(
    ("prompt", "extra"),
    [
        pytest.param("前回のWIを確認して", {}, id="no-name"),
        pytest.param(f"x{_FIRST}", {}, id="embedded"),
        pytest.param(f"{_FIRST}を確認して", {"source": "automation"}, id="machine-source"),
        pytest.param(f'<atk-auto source="process-loop" kind="x">\n{_FIRST}を処理して', {}, id="machine-body"),
        pytest.param(f"<task-notification>{_FIRST}</task-notification>", {}, id="harness"),
    ],
)
def test_other_prompts_do_not_receive_lookup(
    capsys: pytest.CaptureFixture[str], request: pytest.FixtureRequest, host_fields: dict, prompt: str, extra: dict
) -> None:
    assert not _prompt_notices(capsys, request.node.name, prompt, **host_fields, **extra)


# test-copy-contract: AskUserQuestionの自由記述の回答から抽出したWI名が、発話と同じ1件の通知にまとまる契約。
def test_ask_user_question_answer_receives_lookup(tmp_path: pathlib.Path) -> None:
    payload = _ask_user_question_payload("wi-name-answer", {"response": f"{_FIRST}と{_SECOND}の順で"})
    result = _run(payload, state_dir=tmp_path)
    assert result.returncode == 0, result.stderr
    context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    notices = [line for line in context.splitlines() if _MARKER in line]
    assert len(notices) == 1
    assert f"`atk wi show {_FIRST} {_SECOND}`" in notices[0]
