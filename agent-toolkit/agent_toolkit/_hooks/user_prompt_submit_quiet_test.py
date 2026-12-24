import json

import pytest

from agent_toolkit._hooks import user_prompt_submit


@pytest.mark.parametrize("prompt", ["変更を続ける", "$agent-toolkit:atk-mode"])
def test_initial_preparation_does_not_receive_missing_skill_warning(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    prompt: str,
) -> None:
    session_id = "quiet-output"
    monkeypatch.setattr(user_prompt_submit, "_is_machine_injected", lambda *_args: False)
    monkeypatch.setattr(user_prompt_submit.session_title, "proposed_title", lambda *_args: None)

    payload = json.dumps({"session_id": session_id, "prompt": prompt, "turn_id": "codex"})
    assert user_prompt_submit.main(payload) == 0

    for _ in range(2):
        output = capsys.readouterr().out
        assert "未取得" not in output and 'kind="warn"' not in output
        assert user_prompt_submit.main(payload) == 0
    output = capsys.readouterr().out
    assert "未取得" not in output and 'kind="warn"' not in output
