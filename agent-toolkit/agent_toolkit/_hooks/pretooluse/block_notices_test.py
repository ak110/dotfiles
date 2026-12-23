"""PreToolUseの遮断が原因と次の操作を伝える。

入力は既存dispatchテストと同じClaude Code・Codexのhook payload形式を用いる。
Stopの遮断はツールの実行前ではないため、この文を含めない。
"""

import json
import pathlib
import re

import pytest

from agent_toolkit._hooks import notice
from agent_toolkit._hooks.pretooluse import dispatch

_RESULT = "この呼び出しは全体を実行していない（同じ呼び出しに含まれる他のコマンドや処理を含む）。"


@pytest.mark.parametrize("codex", [False, True])
@pytest.mark.parametrize(
    "case",
    [
        "atk_pipe",
        "heredoc",
        "process_kill",
        "options",
        "commit_format",
    ],
)
def test_block_notices_preserve_cause_and_next_action(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], codex: bool, case: str
) -> None:
    commands = {
        "atk_pipe": "cat <<'EOF' > sample.txt\n生成する本文\nEOF\natk --help | cat",
        "heredoc": "cat <<EOF\n`date`\nEOF",
        "process_kill": "pkill unknown",
        "options": "rg -- value --glob '*.md' .",
        "commit_format": "git commit -m 'fix: 件名\n本文'",
    }
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": commands[case]},
        "session_id": f"block-{case}-{codex}",
        "cwd": str(tmp_path),
    }
    if codex:
        payload["turn_id"] = "codex-turn"
    code = dispatch.main(json.dumps(payload, ensure_ascii=False))
    captured = capsys.readouterr()
    if case in {"atk_pipe", "options", "commit_format"}:
        assert code == 0
        assert _RESULT not in captured.err
        message = json.loads(captured.out)["hookSpecificOutput"]["additionalContext"]
        assert 'kind="warn"' in message
        return
    assert code == 0, captured
    assert not captured.err
    specific = json.loads(captured.out)["hookSpecificOutput"]
    assert specific["permissionDecision"] == "deny"
    blocks = re.findall(
        r'<atk-auto source="[^"]+" kind="block">\n(.*?)\n</atk-auto>', specific["permissionDecisionReason"], re.DOTALL
    )
    assert len(blocks) == 1, captured.out
    body = blocks[0]
    assert _RESULT not in body
    reason, action = body.split("\n", 1)
    assert reason.strip()
    assert action.strip()


def test_repeated_warning_preserves_normal_operation(capsys: pytest.CaptureFixture[str]) -> None:
    notice.set_warning_session_id("escalated-block")
    warning = notice.warning_formatter("pretooluse")
    for _ in range(2):
        warning(
            "失敗する操作",
            fix="入力を直す",
            cause="case",
            session_id="escalated-block",
            removable_cause=True,
            escalate_on_repeat=True,
        )
    body = capsys.readouterr().err
    assert not body
    assert _RESULT not in notice.block_formatter("stop")("終了工程が残る", fix="工程へ戻る")
