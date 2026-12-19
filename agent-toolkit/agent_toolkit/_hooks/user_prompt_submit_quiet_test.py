"""UserPromptSubmitの同時通知が必要な指示を1回届けることを検証する。"""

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


def test_only_manual_claude_input_contributes_to_demand(monkeypatch, capsys):
    from agent_toolkit._common import usage_demand

    seen = []
    monkeypatch.setattr(usage_demand, "record_manual", lambda: seen.append(True))
    monkeypatch.setattr(user_prompt_submit, "is_delegated", lambda _: False)
    monkeypatch.setattr(user_prompt_submit.session_title, "proposed_title", lambda *_args: None)
    for overrides in ({}, {"source": "machine"}, {"turn_id": "codex"}, {"agent_id": "child"}):
        payload = {"session_id": "manual", "prompt": "続けて", **overrides}
        assert user_prompt_submit.main(json.dumps(payload)) == 0
        capsys.readouterr()
    assert seen == [True]
