import sync_codex_agents as subject
from _scripts_test_helpers import TWO_LAYER_WAIT_HEADING


def test_generated_codex_agents_carries_no_toolkit_norms() -> None:
    generated = (subject.REPO_ROOT / subject.TARGET).read_text(encoding="utf-8")
    assert generated == subject.render()
    assert 'source="agent-toolkit"' not in generated and "share/rules/" not in generated
    assert TWO_LAYER_WAIT_HEADING not in generated
