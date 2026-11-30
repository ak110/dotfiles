"""Codex向けに生成する`AGENTS.md`（`sync_codex_agents.py`の出力）が原本と一致し、agent-toolkitの規範を含まないことを検証する。"""

import sync_codex_agents as subject
from _scripts_test_helpers import TWO_LAYER_WAIT_HEADING


def test_generated_codex_agents_carries_no_toolkit_norms() -> None:
    generated = (subject.REPO_ROOT / subject.TARGET).read_text(encoding="utf-8")
    assert generated == subject.render()
    # 規範の本文はagent-toolkitのスキルが持ち、Codexの`AGENTS.md`は個人用の規範だけを運ぶ。
    assert 'source="agent-toolkit"' not in generated and "share/rules/" not in generated
    assert TWO_LAYER_WAIT_HEADING not in generated
