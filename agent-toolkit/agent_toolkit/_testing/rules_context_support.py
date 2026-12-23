from __future__ import annotations

import json
import re

import pytest

from agent_toolkit._hooks import rules_context

ENTRY_GUIDANCE_COMMAND = re.compile(r"(?:\$atk-mode|/(?:agent-toolkit:)?atk-mode)[^\S\r\n]+(?P<work>[^\s`\"']+)")


@pytest.fixture(autouse=True)
def _disable_review_model_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_SESSION_REVIEW_AUTO_START", "false")


def _output(capsys: pytest.CaptureFixture[str]) -> str:
    raw = capsys.readouterr().out
    return "" if not raw else json.loads(raw)["hookSpecificOutput"]["additionalContext"]


def _session_start_length_report(output: str) -> str:
    """SessionStartの追加本文が上限を超えた場合の失敗本文を組み立てる。

    超過分と区分別の長さを示し、追随すべき通知を失敗本文から確定できるようにする。
    """
    total = len(output)
    overage = total - rules_context.CLAUDE_CODE_OUTPUT_LIMIT
    breakdown = "、".join(f"{block.split('>', 1)[0]}={len(block)}文字" for block in output.split("<atk-auto ")[1:])
    return (
        f"SessionStartの追加本文が{total}文字であり、上限{rules_context.CLAUDE_CODE_OUTPUT_LIMIT}文字を"
        f"{overage}文字超過した。区分別の長さ: {breakdown}"
    )
