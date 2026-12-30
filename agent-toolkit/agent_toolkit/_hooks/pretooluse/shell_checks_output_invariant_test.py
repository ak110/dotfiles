from pathlib import Path

import pytest

from agent_toolkit._testing.pretooluse_support import _additional_context, _run
from agent_toolkit._testing.shell_checks_support import _existing_work_contract as _existing_work_contract


@pytest.mark.parametrize("fields", [{"turn_id": "codex"}, {"runtime": "agy"}])
def test_verification_output_files_are_allowed_but_loss_is_warned(fields: dict[str, str]) -> None:

    guide = Path(__file__).resolve().parents[4] / ".claude/skills/develop-dotfiles/references/verification-execution.md"
    example = guide.read_text(encoding="utf-8").split("### 操作例2")[1].split("```bash")[1].split("```")[0]
    assert "atk run-script verification -- run" in example
    for command, warning in [
        (example, False),
        ("atk wi show sample.md | head -3", True),
        ("atk run-script verification -- run a.py > /dev/null", True),
        ("atk run-script verification -- run a.py >out 2>/dev/null", True),
        ("atk run-script verification -- run a.py | head -3", True),
    ]:
        result = _run({"tool_name": "Bash", "tool_input": {"command": command}, **fields})
        assert result.returncode == 0
        assert ("結果と終了状態を直接受領できない入力" in _additional_context(result)) is warning, command
