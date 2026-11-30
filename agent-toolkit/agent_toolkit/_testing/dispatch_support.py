import json

import pytest

from agent_toolkit._hooks import work_contract
from agent_toolkit._testing.hook_output_contract import validate_hook_output


def _denial_reason(captured) -> str:
    assert not captured.err
    response = json.loads(captured.out) if captured.out else {}
    specific = response.get("hookSpecificOutput", {})
    reason = specific.get("permissionDecisionReason", "")
    if reason:
        assert specific["permissionDecision"] == "deny"
    return reason


@pytest.fixture(autouse=True)
def _existing_work_contract(tmp_path, monkeypatch):
    """個別チェックの通知契約を、作業契約を作成済みの状態で検証する。"""
    path = tmp_path / "work-contract.md"
    path.write_text("目的: 個別チェックの検証\n", encoding="utf-8")
    monkeypatch.setattr(work_contract, "record_path", lambda *_args, **_kwargs: path)


def _assert_plain_pass(result, host: str) -> None:
    """資料取得後の通過をホストの公開契約で返す。"""
    assert result.returncode == 0, result.stderr
    assert not result.stderr
    output = json.loads(result.stdout) if result.stdout else {}
    assert not validate_hook_output("PreToolUse", output, host=host)
    if host == "codex":
        assert not output
    else:
        specific = output["hookSpecificOutput"]
        assert specific["permissionDecision"] == "allow"
        assert "additionalContext" not in specific
