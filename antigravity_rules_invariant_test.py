from pathlib import Path

_ROOT = Path(__file__).resolve().parent
_TOOLKIT = _ROOT / "agent-toolkit"


def test_operation_rules_reach_quality_and_verification_materials() -> None:
    entry = (_TOOLKIT / "skills/atk-mode/SKILL.md").read_text(encoding="utf-8")
    items = [line for line in entry.splitlines() if line.startswith("- ")]
    assert any("検証" in line and "verify-changes" in line for line in items)
    assert any("check-execution" in line for line in entry.splitlines())
    assert (_TOOLKIT / "skills/verify-changes/SKILL.md").is_file()
    assert (_ROOT / "agent-basics/skills/check-execution/SKILL.md").is_file()
